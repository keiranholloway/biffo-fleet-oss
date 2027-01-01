"""R2: read-only checks the consumer runs itself (with its own credentials) and hands to the
closer/verifier as evidence. Each check returns {"ok": bool, "evidence": str}. Evidence never
contains secrets: file checks report presence and mode only, token checks only an expiry date.
Checks never raise; an error is {"ok": False, "evidence": "error: ..."}.
"""
from __future__ import annotations

import base64
import functools
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from consumer import missing_tool
from consumer.credentials import cloudwatch_credentials_for, env_for, gh_env
from consumer import config, event_state, intake
from consumer.owner_comments import trusted_issues
from consumer.reads import COULD_NOT_READ

EDGE_LOG_GROUP = config.get().edge_log_group_name  # [aws] edge_log_group (default /aws/lambda/<edge_lambda_name>)
_HTTP_404_RE = re.compile(r"\bHTTP 404\b")  # gh's status report; a bare "404" can be part of a quoted URL


def _result(ok: bool, evidence: str) -> dict:
    return {"ok": bool(ok), "evidence": evidence}


def _since_epoch(since) -> float:
    """Epoch seconds from a number, ISO-8601 string, or None (= 0)."""
    if since in (None, ""):
        return 0.0
    if isinstance(since, (int, float)):
        return float(since)
    s = str(since).strip()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _gh(args: list[str], repo: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120,
                          env=env or gh_env(repo, args, env_for))


def _split_ref(ref: str) -> tuple[str, str]:
    m = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", ref.strip())
    if not m:
        raise ValueError(f"not an owner/repo#N reference: {ref!r}")
    return m.group(1), m.group(2)


def _safe(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as e:  # noqa: BLE001
            return _result(False, f"error: {type(e).__name__}: {str(e)[:200]}")
    return wrapper


@_safe
def file_exists(path: str) -> dict:
    p = Path(os.path.expanduser(path))
    if not p.exists():
        return _result(False, f"file_exists({path}): absent")
    mode = oct(p.stat().st_mode & 0o777)
    return _result(True, f"file_exists({path}): present, mode {mode}")


@_safe
def event_received(event_type: str, repo: str, since=None) -> dict:
    last = event_state.last_received(repo, event_type)
    label = f"event_received({event_type}, {repo}, {since or 'ever'})"
    if last is COULD_NOT_READ:  # not "none recorded": the state file could not be read
        return _result(False, f"error: {label}: the event state file could not be read")
    if last is None:
        return _result(False, f"{label}: none recorded")
    when = datetime.fromtimestamp(last, timezone.utc).isoformat()
    if last < _since_epoch(since):
        return _result(False, f"{label}: last received {when}, before since")
    return _result(True, f"{label}: last received {when}")


@_safe
def edge_lambda_matches(client=None) -> dict:
    from consumer import edge_deploy  # noqa: PLC0415

    if client is None:
        import boto3  # noqa: PLC0415

        client = boto3.client("lambda")
    expected = edge_deploy.zip_sha256(edge_deploy.build_zip())
    live = client.get_function_configuration(FunctionName=edge_deploy.FUNCTION_NAME).get("CodeSha256")
    return _result(live == expected, f"edge_lambda_matches: deployed {live}, built {expected}")


@_safe
def edge_drops(reason_prefix: str, since=None, client=None, repo: str | None = None) -> dict:
    """ok is True when the query succeeds; the count is the evidence."""
    if client is None:
        import boto3  # noqa: PLC0415

        creds = cloudwatch_credentials_for(repo or config.get().fleet_repo)
        client = boto3.client(
            "logs", aws_access_key_id=creds["aws_access_key_id"],
            aws_secret_access_key=creds["aws_secret_access_key"], region_name=creds["region"],
        )
    start_ms = int(_since_epoch(since) * 1000)
    needle = f"edge: dropped {reason_prefix}"
    count, token = 0, None
    while True:
        kw = {"logGroupName": EDGE_LOG_GROUP, "startTime": start_ms, "filterPattern": f'"{needle}"'}
        if token:
            kw["nextToken"] = token
        page = client.filter_log_events(**kw)
        count += sum(1 for e in page.get("events", []) if needle in e.get("message", ""))
        token = page.get("nextToken")
        if not token:
            break
    return _result(True, f"edge_drops({reason_prefix}, {since or 'ever'}): {count} dropped")


_WORKFLOW_FILE = re.compile(r"(\d+|[\w.-]+\.ya?ml)")


def workflow_lookup(repo: str, workflow: str) -> tuple[str, str]:
    """Resolve a workflow's file name, id or display name to what the runs endpoint takes.
    Returns (status, ref): status is "ok" (ref is the file name or id), "missing" (the repo has no such
    workflow) or "error" (could not be read, so not known to be missing)."""
    try:
        if _WORKFLOW_FILE.fullmatch(workflow):
            out = _gh(["api", f"repos/{repo}/actions/workflows/{workflow}"], repo)
            if out.returncode == 0:
                return "ok", workflow
            return ("missing" if _HTTP_404_RE.search(out.stderr or "") else "error"), workflow
        found = list_workflows(repo)
        if found is None:
            return "error", workflow
        want = workflow.strip().lower()
        for file, name in found:
            if name.strip().lower() == want:
                return "ok", file
        return "missing", workflow
    except Exception:  # noqa: BLE001
        return "error", workflow


def list_workflows(repo: str) -> list[tuple[str, str]] | None:
    """(file name, display name) of the repo's Actions workflows; None when they cannot be read. Not a primitive."""
    out = _gh(["api", f"repos/{repo}/actions/workflows?per_page=100"], repo)
    if out.returncode != 0:
        return None
    return [(str(w.get("path", "")).rsplit("/", 1)[-1] or str(w.get("id")), str(w.get("name", "")))
            for w in json.loads(out.stdout).get("workflows", [])]


def workflows_run_at(repo: str, sha: str) -> set[str] | None:
    """The file names of the workflows with a run at `sha`; None when the runs cannot be read. Not a primitive."""
    try:
        out = _gh(["api", f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100"], repo)
        if out.returncode != 0:
            return None
        return {str(r.get("path", "")).rsplit("/", 1)[-1] for r in json.loads(out.stdout).get("workflow_runs", [])}
    except Exception:  # noqa: BLE001
        return None


_FULL_SHA = re.compile(r"[0-9a-f]{40}")
FAILED_CONCLUSIONS = ("failure", "cancelled", "timed_out", "startup_failure", "action_required")
_LATER_RUNS = 20  # the newest runs of the workflow on the commit's branch read for a later run that contains it
_COMPARES = 5     # of which at most this many distinct commits are compared


def workflow_state(repo: str, workflow: str) -> str | None:
    """The workflow's Actions state (`active`, `disabled_manually`, `disabled_inactivity`, ...); None when unreadable.
    `workflow` is a file name or id. Not a primitive."""
    try:
        out = _gh(["api", f"repos/{repo}/actions/workflows/{workflow}", "--jq", ".state"], repo)
    except Exception:  # noqa: BLE001
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def full_sha(repo: str, sha: str) -> str | bool | None:
    """The full sha when `repo` has the commit, False when GitHub says it does not, None when it could not be read."""
    try:
        out = _gh(["api", f"repos/{repo}/commits/{sha}", "--jq", ".sha"], repo)
    except Exception:  # noqa: BLE001 -- no token for the owner, a timeout: not known either way
        return None
    if out.returncode == 0 and _FULL_SHA.fullmatch(out.stdout.strip()):
        return out.stdout.strip()
    return False if re.search(r"\bHTTP (404|422)\b|No commit found", out.stderr or "") else None


def _default_branch(repo: str) -> str | None:
    out = _gh(["api", f"repos/{repo}", "--jq", ".default_branch"], repo)
    return out.stdout.strip() or None if out.returncode == 0 else None


def _compare(repo: str, sha: str, head: str) -> bool | None:
    """True when `head` is a later commit that contains `sha`, False when it is not, None when the compare could
    not be read (a failed call is unknown, never "not contained")."""
    out = _gh(["api", f"repos/{repo}/compare/{sha}...{head}", "--jq", ".status"], repo)
    if out.returncode != 0:
        return None
    return out.stdout.strip() in ("ahead", "identical")


def _contains(repo: str, sha: str, head: str) -> bool:
    """True when `head` is a later commit that contains `sha`. An unreadable compare is False here: for a caller
    that must tell "not contained" from "could not read" (workflow_succeeded), use _compare, which says None."""
    return _compare(repo, sha, head) is True


@_safe
def workflow_succeeded(repo: str, workflow: str, sha: str) -> dict:
    """`workflow` is the workflow's file name, id or display name; `sha` may be short. Met by a successful run at
    the commit, or at a later commit on its branch that contains it: a deploy runs only for the newest push, and a
    CI run that failed in an outage is followed by green ones. `failed` (it can never be met; waiting.check_met
    returns FAILED and recheck() routes the item on) when the commit's runs all finished, one failed, and no later
    run that contains it succeeded or is still running. Items otherwise
    waited for ever on a failed run, on a commit no deploy ran at, and on a short sha the runs endpoint never
    matches."""
    label = f"workflow_succeeded({repo}, {workflow}, {sha[:10]})"
    ref = workflow
    if not _WORKFLOW_FILE.fullmatch(workflow):
        status, ref = workflow_lookup(repo, workflow)
        if status == "missing":
            return {**_result(False, f"{label}: no such workflow in the repo"), "unevaluable": True}
        if status != "ok":
            return _result(False, f"error: {label}: gh error (the workflow could not be looked up)")
    full = sha if _FULL_SHA.fullmatch(sha) else full_sha(repo, sha)
    if full is None:
        return _result(False, f"error: {label}: the commit could not be read")
    if full is False:
        return {**_result(False, f"{label}: no such commit in the repo"), "unevaluable": True}
    out = _gh(["api", f"repos/{repo}/actions/workflows/{ref}/runs?head_sha={full}&per_page=20"], repo)
    if out.returncode != 0:
        if _HTTP_404_RE.search(out.stderr or ""):
            return {**_result(False, f"{label}: no such workflow in the repo"), "unevaluable": True}
        return _result(False, f"error: {label}: gh error (the runs at the commit could not be read)")
    runs = json.loads(out.stdout).get("workflow_runs", [])
    if any(r.get("conclusion") == "success" for r in runs):
        return _result(True, f"{label}: {len(runs)} runs, success=True")
    if any(r.get("status") != "completed" for r in runs):
        return _result(False, f"{label}: {len(runs)} runs, still running")
    branch = next((r.get("head_branch") for r in runs if r.get("head_branch")), None)
    unread = False  # a read the later-runs search rests on failed: the wait is UNKNOWN, never `failed`
    if not branch:
        branch = _default_branch(repo)
        unread = not branch  # not "the later runs are none": they could not be looked for
    in_flight = False
    later_failed: list[str] = []  # conclusion of the newest later run that contains the commit, when it failed
    if branch:
        out = _gh(["api", f"repos/{repo}/actions/workflows/{ref}/runs?branch={branch}&per_page={_LATER_RUNS}"], repo)
        if out.returncode != 0:
            return _result(False, f"error: {label}: gh error (the later runs could not be read)")
        seen: set[str] = set()
        for r in json.loads(out.stdout).get("workflow_runs", []):  # newest first
            head = r.get("head_sha") or ""
            done_bad = r.get("status") == "completed" and r.get("conclusion") in FAILED_CONCLUSIONS
            if head in seen or head == full or not (
                    r.get("conclusion") == "success" or r.get("status") != "completed" or done_bad):
                continue
            if len(seen) >= _COMPARES:
                break
            seen.add(head)
            contained = _compare(repo, full, head)
            if contained is None:  # not "does not contain it": a later success may be what it did not show
                unread = True
                continue
            if contained:
                if r.get("conclusion") == "success":
                    return _result(True, f"{label}: met by the later successful run at {head[:10]}, which contains it")
                if done_bad:
                    if not later_failed and not in_flight:
                        later_failed = [str(r.get("conclusion"))]
                else:
                    in_flight = True
    if unread and not in_flight:
        return _result(False, f"error: {label}: a later run's containment of the commit (or the default branch) "
                              f"could not be read, so whether a later run carries it is unknown")
    if not in_flight:
        # A disabled workflow starts nothing: no run is coming, so the wait can never be met (an item
        # once waited on a `disabled_manually` Deploy).
        state = workflow_state(repo, ref)
        if state and state.startswith("disabled"):
            return {**_result(False, f"{label}: the workflow is {state}, so no run will come"), "failed": True}
    failed = sorted({str(r.get("conclusion")) for r in runs if r.get("conclusion") in FAILED_CONCLUSIONS})
    failed = failed or later_failed  # a scheduled workflow never runs at the commit; its later failure ends the wait
    if failed and not in_flight:
        return {**_result(False, f"{label}: {', '.join(failed)}, and no later run that contains it succeeded"),
                "failed": True}
    return _result(False, f"{label}: {len(runs)} runs, not yet succeeded")


RESYNC_WORKFLOW = "plugin-staleness-report.yml"  # biffo-template's report: opens the plugin resync PRs
_PROVENANCE = "services/{plugin}/.biffo-plugin-provenance.json"
_DELIVERY_ERROR = "error"


def _read_file(repo: str, path: str, ref: str | None = None) -> tuple[str, str | None]:
    """("ok", text) | ("absent", None) | ("error", None): a file at the repo's `ref` (default branch)."""
    api = f"repos/{repo}/contents/{path}" + (f"?ref={ref}" if ref else "")
    out = _gh(["api", "-H", "Accept: application/vnd.github.raw", api], repo)
    if out.returncode == 0:
        return "ok", out.stdout
    return ("absent" if _HTTP_404_RE.search(out.stderr or "") else _DELIVERY_ERROR), None


def _last_commit_touching(repo: str, path: str, ref: str) -> str | None:
    out = _gh(["api", f"repos/{repo}/commits?path={path}&sha={ref}&per_page=1", "--jq", ".[0].sha"], repo)
    sha = out.stdout.strip() if out.returncode == 0 else ""
    return sha if _FULL_SHA.fullmatch(sha) else None


def _git_contains(clone: Path, sha: str):
    """True when the clone's HEAD contains `sha`; False when it does not or the clone has not fetched it;
    COULD_NOT_READ when git could not say (self_deploy.ancestry_answer())."""
    from consumer import self_deploy

    out = subprocess.run(["git", "-C", str(clone), "merge-base", "--is-ancestor", sha, "HEAD"],
                         capture_output=True, text=True, timeout=60)
    return self_deploy.ancestry_answer(out, sha, "HEAD")


def _resync_due(plugin_repo: str, sha: str) -> bool:
    """True, and recorded, the first time a resync is wanted for this plugin sha: at most one dispatch per sha."""
    path = config.get().state_dir / "plugin-resync.json"
    try:
        seen = json.loads(path.read_text()) if path.exists() else {}
    except (OSError, ValueError):
        seen = {}
    if not isinstance(seen, dict):
        seen = {}
    key = f"{plugin_repo.lower()}@{sha.lower()}"
    if key in seen:
        return False
    seen[key] = time.time()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(seen))
    except OSError:
        pass
    return True


def _resync_forget(plugin_repo: str, sha: str) -> None:
    """Removes the plugin sha's resync record, so a failed dispatch is retried on the next re-check."""
    path = config.get().state_dir / "plugin-resync.json"
    try:
        seen = json.loads(path.read_text())
        if seen.pop(f"{plugin_repo.lower()}@{sha.lower()}", None) is not None:
            path.write_text(json.dumps(seen))
    except (OSError, ValueError, AttributeError):
        pass


def _open_resync_issue(instance: str, names: list[str], plugin_repo: str | None = None, sha: str | None = None):
    """True when `instance` has an open plugin-staleness or resync issue naming one of the plugin's names that can
    deliver `sha`: not waiting or needs-human, and its named commit (if any) is `sha` or contains it. Also True when
    the issues, or the comparison of an issue's commit with `sha`, could not be read: a resync may be open, so none is
    dispatched (a second one would be a duplicate). An issue without the intake label does not count; COULD_NOT_READ
    when no other issue counts and one's labels could not be read."""
    out = _gh(["api", f"repos/{instance}/issues?state=open&per_page=100"], instance)
    if out.returncode != 0:
        print(f"checks: could not read {instance}'s open issues: a resync may be open, none is dispatched", flush=True)
        return True
    try:
        issues = json.loads(out.stdout or "[]")
    except ValueError:
        print(f"checks: could not read {instance}'s open issues: a resync may be open, none is dispatched", flush=True)
        return True
    unread = False
    # The template's staleness workflow files as the fleet's App, and owners file resyncs by hand.
    for issue in trusted_issues(issues if isinstance(issues, list) else [], owners=True):
        if issue.get("pull_request"):
            continue
        title = str(issue.get("title") or "").lower()
        if not (("staleness" in title or "resync" in title) and any(n.lower() in title for n in names)):
            continue
        labels = {str(lb.get("name") if isinstance(lb, dict) else lb).lower() for lb in issue.get("labels") or []}
        if labels & {"waiting", "needs-human"}:
            continue
        allowed = intake.may_reuse(instance, issue.get("number"), issue.get("labels"))
        if allowed is COULD_NOT_READ:
            unread = True
        if allowed is not True:
            continue
        named = re.search(r"\bat\s+`?([0-9a-f]{7,40})\b", title)
        if named and sha and plugin_repo:
            n = named.group(1)
            if sha.lower().startswith(n) or n.startswith(sha.lower()):
                return True
            contained = _compare(plugin_repo, sha, n)
            if contained is None:  # not "does not contain": that issue may be the resync for this sha
                print(f"checks: could not compare {sha[:10]} with {n} in {plugin_repo}: a resync may be open, none is "
                      "dispatched", flush=True)
                return True
            if not contained:
                continue
        return True
    if unread:
        print(f"checks: could not read the labels of a resync issue in {instance}: none is dispatched", flush=True)
        return COULD_NOT_READ
    return False


def _start_resync(plugin_repo: str, sha: str, behind_instances: list[str], names: list[str]) -> str:
    """Dispatches biffo-template's plugin-staleness-report, once per plugin sha, when no open resync issue exists in
    a platform that is behind; what was done."""
    template = config.get().template_repo
    if not template:
        return "no template repo is configured, so no resync was started"
    unread = False
    for inst in behind_instances:
        found = _open_resync_issue(inst, names, plugin_repo, sha)
        if found is COULD_NOT_READ:
            unread = True
        elif found:
            return "a plugin-staleness or resync issue is already open, so no resync was dispatched"
    if unread:  # nothing is recorded, so the next re-check looks again
        return "whether a resync issue carries the intake label could not be read, so no resync was dispatched yet"
    if not _resync_due(plugin_repo, sha):
        return f"a resync was already dispatched for this commit ({template} {RESYNC_WORKFLOW})"
    try:
        out = _gh(["workflow", "run", RESYNC_WORKFLOW, "--repo", template], template)
    except Exception:  # noqa: BLE001 -- a raised dispatch must not leave the record suppressing re-checks
        _resync_forget(plugin_repo, sha)
        raise
    if out.returncode != 0:
        _resync_forget(plugin_repo, sha)
        return f"the resync dispatch of {RESYNC_WORKFLOW} in {template} failed"
    return f"started the resync: dispatched {RESYNC_WORKFLOW} in {template}"


def _dir_exists(inst: str, name: str) -> bool | None:
    """True when the instance has a services/<name>/ directory; False when it has none; None when unreadable."""
    out = _gh(["api", f"repos/{inst}/contents/services/{name}"], inst)
    if out.returncode == 0:
        try:
            return bool(json.loads(out.stdout or "null"))
        except ValueError:
            return None
    return False if _HTTP_404_RE.search(out.stderr or "") else None


def _vendoring_scan(plugin_repo: str, names: list[str]) -> tuple[list[tuple[str, str, str]], list[str]]:
    """([(instance repo, provenance path, provenance text)], problems). A vendored copy is the instance's
    services/<name>/ for any of the plugin's names, whatever its provenance `origin` says (a local install records a
    local path). Fails closed: a directory whose provenance is missing, unreadable or malformed is a problem."""
    from consumer.repos import load_enabled_repos

    found, problems = [], []
    for inst in sorted(load_enabled_repos()):
        if inst.lower() == plugin_repo.lower():
            continue
        for name in names:
            path = _PROVENANCE.format(plugin=name)
            status, text = _read_file(inst, path)
            if status == "ok":
                try:
                    ok = isinstance(json.loads(text), dict)
                except (ValueError, TypeError):
                    ok = False
                if ok:
                    found.append((inst, path, text))
                    break
                problems.append(f"{inst}'s services/{name}/ provenance is not readable JSON")
            elif status == _DELIVERY_ERROR:
                problems.append(f"{inst}'s services/{name}/ provenance could not be read")
            else:
                present = _dir_exists(inst, name)
                if present is None:
                    problems.append(f"{inst}'s services/{name}/ could not be checked")
                elif present:
                    problems.append(f"{inst} has services/{name}/ but no provenance file to match")
    return found, problems


def _vendoring_instances(plugin_repo: str, names: list[str]) -> tuple[list[tuple[str, str, str]], bool]:
    """([(instance repo, vendored dir path, provenance text)], complete) over the enabled repos."""
    found, problems = _vendoring_scan(plugin_repo, names)
    return found, not problems


CORE_STATE_UNVERIFIED = "Core-side state unverified"


# The plugin host's 503 detail until the plugin reports one (plugin_host/mount.py, _reconcile_status).
_NOT_RECONCILED = "has not reported a successful reconcile"


def _fetch_reconcile(url: str) -> str | None:
    """The plugin sha its reconcile-status endpoint reports as last reconciled; "" when the plugin host answers that
    there is no successful reconcile yet; None when unreadable."""
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(url, timeout=20) as resp:  # noqa: S310 -- URL is from the plugin's manifest
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace") if e.code == 503 else ""
        except Exception:  # noqa: BLE001
            return None
        return "" if _NOT_RECONCILED in body else None
    except Exception:  # noqa: BLE001
        return None
    sha = str((data or {}).get("sha") or "") if isinstance(data, dict) else ""
    return sha if re.fullmatch(r"[0-9a-fA-F]{7,40}", sha) else None


def reconcile_url(manifest: str) -> str | None:
    """The plugin's reconcile-status endpoint, declared in biffo.plugin.json as {"reconcile": {"status_url": ...}}."""
    try:
        rec = (json.loads(manifest) or {}).get("reconcile")
    except ValueError:
        return None
    url = str(rec.get("status_url") or "") if isinstance(rec, dict) else ""
    return url if url.startswith(("http://", "https://")) else None


def _core_state(repo: str, sha: str, label: str, manifest: str) -> tuple[str, str]:
    """("reconciled" | "stale" | "unverified" | "unreadable", evidence). A plugin's Core-side seeded state (workflow
    definitions, agent rows, catalog rows) is part of what delivered means: a plugin that reports its reconcile
    must have one at or after `sha`; one that reports none is `unverified`."""
    url = reconcile_url(manifest)
    if url is None:
        return "unverified", f"{CORE_STATE_UNVERIFIED}: the plugin reports no reconcile status"
    reported = _fetch_reconcile(url)
    if reported is None:
        return "unreadable", f"{label}: the plugin's reconcile status at {url} could not be read"
    if not reported:  # answered, not unread: "" would otherwise prefix-match any sha below
        return "stale", f"Core-side state has no successful reconcile reported at {url}"
    if reported.startswith(sha) or sha.startswith(reported):
        return "reconciled", f"Core-side state reconciled at {reported[:10]}"
    contained = _compare(repo, sha, reported)
    if contained is None:
        return "unreadable", f"{label}: the comparison of {sha[:10]} with the reconcile status {reported[:10]} could not be read"
    if contained:
        return "reconciled", f"Core-side state reconciled at {reported[:10]}"
    return "stale", f"Core-side state last reconciled at {reported[:10]}, before {sha[:10]}"


def _delivered_plugin(repo: str, sha: str, label: str, manifest: str) -> dict:
    repo_name = repo.split("/", 1)[1]
    names = [repo_name]
    try:
        declared = str((json.loads(manifest) or {}).get("name") or "")
    except ValueError:
        declared = ""
    for n in (declared, repo_name.removeprefix("biffo-plugin-")):
        if n and n not in names:
            names.append(n)
    instances, problems = _vendoring_scan(repo, names)
    if problems:
        return _result(False, f"error: {label}: an instance's vendored copy could not be matched or read: {'; '.join(problems)}")
    if not instances:
        return _result(True, f"{label}: no enabled instance vendors the plugin, so it is delivered at merge")
    behind, behind_instances, waiting_deploy = [], [], []
    broken, unread, unseen = [], [], False  # every instance is read: tracked_by() needs each failed deploy
    failed_workflows: dict[str, list[str]] = {}  # of the instances with more than one deploy workflow
    for inst, path, text in instances:
        vendored = str((json.loads(text) or {}).get("sha") or "")
        has = bool(vendored) and (vendored.startswith(sha) or sha.startswith(vendored))
        if vendored and not has:
            has = _compare(repo, sha, vendored)
            if has is None:
                unread.append(f"the comparison of {sha[:10]} with {inst}'s vendored {vendored[:10]} could not be read")
                continue
        if not has:
            behind.append(f"{inst} vendors {vendored[:10] or 'unknown'}")
            behind_instances.append(inst)
            continue
        branch = config.get().base_branch
        recorded = _last_commit_touching(inst, path, branch)
        from consumer.deploy_gate import deploy_workflows  # lazy: deploy_gate imports closure

        workflows = deploy_workflows(inst)
        if recorded is None:
            unread.append(f"the commit that recorded {inst}'s vendored copy could not be read")
            continue
        if workflows is COULD_NOT_READ:  # not "nothing deploys there": the vendored copy is not taken as what runs
            unread.append(f"{inst}'s deploy workflows could not be read")
            continue
        if not workflows:
            continue  # nothing deploys there: the vendored copy is what runs
        if len(workflows) == 1:
            workflow = workflows[0]
            res = workflow_succeeded(inst, workflow, recorded)
        else:
            workflow = "deploys"
            res = _judge_deploys(inst, recorded, workflows)
        if res.get("failed"):
            broken.append((inst, f"{inst}'s deploy failed: {res['evidence']}"))
            if res.get("failed_workflows"):
                failed_workflows.update(res["failed_workflows"])
        elif not res["ok"]:
            unseen = unseen or res.get("evidence", "").startswith("error:")  # not known to have no failed deploy
            waiting_deploy.append(f"{inst} has vendored it, its {workflow} at {recorded[:10]} has not succeeded")
    if broken:
        return {**_result(False, f"{label}: {'; '.join(why for _, why in broken)}"), "failed": True,
                "failed_instances": [inst for inst, _ in broken], "unread_instances": bool(unread) or unseen,
                "failed_workflows": failed_workflows}
    if unread:
        return _result(False, f"error: {label}: {'; '.join(unread)}")
    if behind:
        return _result(False, f"{label}: not delivered: {'; '.join(behind)}; {_start_resync(repo, sha, behind_instances, names)}")
    if waiting_deploy:
        return _result(False, f"{label}: not delivered: {'; '.join(waiting_deploy)}")
    state, why = _core_state(repo, sha, label, manifest)
    if state == "unreadable":
        return _result(False, f"error: {why}")
    if state == "stale":
        return _result(False, f"{label}: not delivered: {why}; waiting on the plugin's reconcile")
    res = _result(True, f"{label}: vendored by {', '.join(i for i, _, _ in instances)} and deployed there; {why}")
    return {**res, "core_state": state}


def _delivered_instance(repo: str, sha: str, label: str, workflow: str) -> dict:
    res = workflow_succeeded(repo, workflow, sha)
    if res["ok"] or res.get("failed") or res.get("unevaluable") or res["evidence"].startswith("error:"):
        return {**res, "evidence": f"{label}: {res['evidence']}"}
    try:
        from consumer import dev_dispatch

        if dev_dispatch.will_run(repo, workflow, sha) is False:  # its filter excludes the change: wait on an ancestor
            events = dev_dispatch._trigger_events(repo, workflow)
            if events is None:  # not "no filter": delivered at merge would be a guess
                return _result(False, f"error: {label}: the triggers of {workflow} could not be read")
            ancestor = dev_dispatch._deploy_matching_ancestor(repo, workflow, sha, events)
            if ancestor is COULD_NOT_READ:  # not "no ancestor matches"
                return _result(False, f"error: {label}: the ancestors of the change could not be read to find the "
                                      f"{workflow} run that carries it")
            if ancestor is None:
                return _result(True, f"{label}: {workflow} does not run for the change, so it is delivered at merge")
            moved = workflow_succeeded(repo, workflow, ancestor)
            if moved.get("failed"):  # that deploy's failure is its own: this change has nothing in it
                return _result(True, f"{label}: {workflow} does not run for the change, so it is delivered at merge "
                                     f"(the deploy of {ancestor[:10]} before it failed)")
            return {**moved, "evidence": f"{label}: via {ancestor[:10]}: {moved['evidence']}"}
    except Exception:  # noqa: BLE001 -- cannot tell: keep the wait on the deploy
        pass
    return {**res, "evidence": f"{label}: {res['evidence']}"}


def _matching_deploys(repo: str, sha: str, workflows: list[str]):
    """Those of `workflows` that a push of `sha` to the base branch starts: by its `push` filter there, or the filter
    of the workflow it is chained to (CI, say). Being chained to another deploy workflow does not count: that one is
    judged itself, and what follows it (a post-deploy smoke test) has no push filter of its own. One whose match cannot be told from the filters (too many changed files to
    list) is included, so it is waited on. One that is absent on the base branch, only planned (pull requests), only
    dispatched or scheduled, or only ever skipped, is left out. COULD_NOT_READ when the changed files, a workflow
    file or its triggers could not be read, or none of the workflows is on the base branch."""
    from consumer import dev_dispatch
    from consumer.deploy_gate import only_skips
    from consumer.deploy_watch import is_deploy_workflow

    branch = config.get().base_branch
    parent, files = dev_dispatch._first_parent_files(repo, sha)
    if parent is COULD_NOT_READ:
        return COULD_NOT_READ
    found, absent = [], 0
    for workflow in workflows:
        content = dev_dispatch._get_json(repo, f"repos/{repo}/contents/.github/workflows/{workflow}?ref={branch}")
        if content is COULD_NOT_READ:
            return COULD_NOT_READ
        if content is None:
            absent += 1
            continue
        try:
            doc = dev_dispatch.read_workflow(base64.b64decode(content.get("content") or "").decode())
        except (ValueError, TypeError, AttributeError):
            doc = None
        events = dev_dispatch.triggers(doc) if doc else None
        if events is None:
            return COULD_NOT_READ
        automatic = {k: v for k, v in events.items() if k == "push"}
        chained = events.get("workflow_run", {}).get("workflows") or []
        upstream = [n for n in (chained if isinstance(chained, list) else [chained]) if not is_deploy_workflow(str(n))]
        if upstream:
            automatic["workflow_run"] = {"workflows": upstream}
        if not automatic:
            continue
        answer = dev_dispatch._runs_on(repo, automatic, branch, files)
        if answer is COULD_NOT_READ:
            return COULD_NOT_READ
        if answer is not False and not only_skips(repo, workflow):
            found.append(workflow)
    return COULD_NOT_READ if absent == len(workflows) else found


def _judge_deploys(repo: str, sha: str, workflows: list[str]) -> dict:
    """The delivery of `sha` in a repo with more than one deploy workflow: every one of _matching_deploys() needs a
    successful run at it or at a later commit containing it. `failed` (with `failed_workflows`) when any of them
    failed; else "error:" evidence when one could not be read; else not met while one has not succeeded."""
    matching = _matching_deploys(repo, sha, workflows)
    if matching is COULD_NOT_READ:
        return _result(False, f"error: the changed files or the triggers of the deploy workflows of {repo} could not "
                              "be read")
    if not matching:
        return _result(True, f"no deploy workflow of {repo} runs for the change, so it is delivered at merge")
    results = [(w, workflow_succeeded(repo, w, sha)) for w in matching]
    failed = [(w, r) for w, r in results if r.get("failed")]
    if failed:
        return {**_result(False, "; ".join(r["evidence"] for _, r in failed)), "failed": True,
                "failed_workflows": {repo: [w for w, _ in failed]}}
    for _, r in results:
        if r.get("unevaluable"):
            return r
    unread = [r["evidence"] for _, r in results if r["evidence"].startswith("error:")]
    if unread:
        return _result(False, unread[0])
    pending = [r["evidence"] for _, r in results if not r["ok"]]
    return _result(not pending, "; ".join(pending or [r["evidence"] for _, r in results]))


def _delivery_path(repo: str) -> tuple[str, str | list[str]]:
    """(path, detail): "local" (the clone), "fleet", "plugin" (the manifest text), "instance" (the deploy workflow
    files), "none", or "error"."""
    from consumer.deploy_gate import deploy_workflows  # lazy: deploy_gate imports closure

    clone = next((p for r, p in config.get().local_deploy_clones.items() if r.lower() == repo.lower()), None)
    if clone is not None:
        return "local", str(clone)
    if repo.lower() == config.get().fleet_repo.lower():
        return "fleet", ""
    status, manifest = _read_file(repo, "biffo.plugin.json")
    if status == "ok":
        return "plugin", manifest or ""
    if status == _DELIVERY_ERROR:
        return _DELIVERY_ERROR, ""
    workflows = deploy_workflows(repo)
    if workflows is COULD_NOT_READ:  # not "has none": nothing is "delivered at merge" over a listing it could not read
        return _DELIVERY_ERROR, "the repo's deploy workflows"
    return ("instance", workflows) if workflows else ("none", "")


def delivery_path(repo: str) -> str:
    """How the repo's merges go live (see delivered); "none" means met at merge. Not a primitive."""
    try:
        path = _delivery_path(repo)[0]
    except Exception:  # noqa: BLE001
        return _DELIVERY_ERROR
    return path


@_safe
def delivered(repo: str, sha: str) -> dict:
    """Met when the change at `sha` is running wherever `repo`'s code runs. The path is resolved from facts:
    a locally deployed repo ([delivery.local_clones], or the fleet's own running checkout): the clone's HEAD contains
    it; a plugin repo (biffo.plugin.json): every enabled instance that vendors it has a provenance sha containing it
    and a dev deploy that succeeded at or after the commit that recorded it (a resync is dispatched once per sha when one is behind and no resync issue is open);
    an instance repo (an active deploy workflow): a successful deploy at it or a later commit containing it; else
    nothing runs it, so it is met at merge. `failed` only when the path is broken (a deploy that failed).

    With one deploy workflow, a change its filter excludes waits on the deploy of the newest earlier commit it does
    match. With more than one (an app and an infrastructure deploy, say), in an instance repo or a plugin's vendoring
    instance, each active one whose push filter for the base branch matches the change (_matching_deploys()) needs a
    successful run at it or a later commit containing it; a failed run of any is a failed delivery, and one that
    does not match holds nothing up, so a change matching none is met at merge. A workflow list, filter or run that
    cannot be read is never met."""
    label = f"delivered({repo}, {sha[:10]})"
    path, detail = _delivery_path(repo)
    if path == "local":
        clone = detail
        has = _git_contains(Path(clone), sha)
        if has is COULD_NOT_READ:
            return _result(False, f"error: {label}: the deploy clone {clone} could not be read")
        return _result(has, f"{label}: the deploy clone {clone} HEAD {'contains' if has else 'does not yet contain'} it")
    if path == "fleet":
        from consumer import self_deploy

        has = self_deploy.running_includes(sha)
        if has is COULD_NOT_READ:  # not "does not yet contain it"
            return _result(False, f"error: {label}: whether the running fleet contains it could not be read")
        return _result(has, f"{label}: the running fleet {'contains' if has else 'does not yet contain'} it")
    if path == "plugin":
        return _delivered_plugin(repo, sha, label, detail)
    if path == "instance":
        if len(detail) == 1:
            return _delivered_instance(repo, sha, label, detail[0])
        res = _judge_deploys(repo, sha, detail)
        error = res["evidence"].startswith("error:")
        return {**res, "evidence": f"error: {label}: {res['evidence'][7:]}" if error else f"{label}: {res['evidence']}"}
    if path == _DELIVERY_ERROR:
        what = detail or "the repo's root"
        return _result(False, f"error: {label}: {what} could not be read")
    return _result(True, f"{label}: nothing runs this repo's code (no deploy workflow, plugin or local clone): delivered at merge")


@_safe
def agent_ran(agent: str, sha: str) -> dict:
    """Met when the run journal (consumer/run_journal.py) holds a run of `agent` (an agent type, or `epic_closer`) on
    fleet code at or after `sha`, a commit of the fleet's repo. An unreadable journal is an error, never met."""
    from consumer import reports, run_journal, self_deploy

    label = f"agent_ran({agent}, {sha[:10]})"
    if agent not in run_journal.KINDS:
        return {**_result(False, f"{label}: no such agent (one of {', '.join(run_journal.KINDS)})"), "unevaluable": True}
    if self_deploy._git("cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:  # not in the clone (yet)
        repo = config.get().fleet_repo
        if not reports.named(repo, f"reading commit {sha[:10]}"):
            return {**_result(False, f"error: {label}: no `[repos] fleet` is set"), "unevaluable": True}
        full = full_sha(repo, sha)
        if full is None:
            return _result(False, f"error: {label}: the commit could not be read")
        if full is False:
            return {**_result(False, f"{label}: no such commit in {repo}, whose code the agents run"),
                    "unevaluable": True}
    ran = run_journal.run_commits(agent)
    unread = False
    for commit in ran:
        has = True if commit.startswith(sha) else self_deploy.ancestry(sha, commit)
        if has is COULD_NOT_READ:  # not "a run on an earlier commit": another run may still show it
            unread = True
        elif has:
            return _result(True, f"{label}: a run on {commit[:10]}")
    if unread:
        return _result(False, f"error: {label}: whether a run's commit contains it could not be read")
    return _result(False, f"{label}: no run on that commit or a later one ({len(ran)} commit(s) with a run)")


@_safe
def tag_exists(repo: str, tag: str) -> dict:
    out = _gh(["api", f"repos/{repo}/git/ref/tags/{tag}"], repo)
    if out.returncode != 0 and not _HTTP_404_RE.search(out.stderr or ""):  # not "absent": it could not be read
        return _result(False, f"error: tag_exists({repo}, {tag}): gh error")
    return _result(out.returncode == 0, f"tag_exists({repo}, {tag}): {'present' if out.returncode == 0 else 'absent'}")


@_safe
def release_published(repo: str, tag: str) -> dict:
    """A published GitHub Release for `tag`; or, in a repo that makes no GitHub Releases and publishes on a tag push
    (e.g. `publish.yml` on `push: tags: v*` puts the package on GitHub Packages), the tag plus a successful run of
    each workflow that tag push starts. A tag with no such workflow is the release itself. A failed tag-push run, with
    none still running, is `failed`."""
    label = f"release_published({repo}, {tag})"
    out = _gh(["api", f"repos/{repo}/releases/tags/{tag}"], repo)
    if out.returncode == 0:
        rel = json.loads(out.stdout)
        ok = not rel.get("draft") and bool(rel.get("published_at"))
        return _result(ok, f"{label}: draft={bool(rel.get('draft'))}, published_at={rel.get('published_at')}")
    if not _HTTP_404_RE.search(out.stderr or ""):  # not "absent": the release could not be read
        return _result(False, f"error: {label}: the release could not be read")
    releases = _gh(["api", f"repos/{repo}/releases?per_page=1"], repo)
    if releases.returncode != 0:
        return _result(False, f"error: {label}: the repo's releases could not be read")
    if json.loads(releases.stdout or "[]"):
        return _result(False, f"{label}: absent")
    tag_ref = _gh(["api", f"repos/{repo}/git/ref/tags/{tag}"], repo)
    if tag_ref.returncode != 0:
        if not _HTTP_404_RE.search(tag_ref.stderr or ""):
            return _result(False, f"error: {label}: the tag could not be read")
        return _result(False, f"{label}: absent (a tag-only repo, and the tag is not pushed)")
    workflows = _tag_push_workflows(repo, tag)
    if workflows is None:
        return _result(False, f"error: {label}: the tag is pushed, but its tag-push workflows cannot be read")
    if not workflows:
        return _result(True, f"{label}: the tag is pushed, and no workflow publishes on it")
    runs_out = _gh(["api", f"repos/{repo}/actions/runs?branch={tag}&per_page=50"], repo)
    if runs_out.returncode != 0:  # not "no run yet": the runs could not be read
        return _result(False, f"error: {label}: the tag is pushed, but its runs could not be read")
    runs = json.loads(runs_out.stdout).get("workflow_runs") or []
    pending, failed = [], []
    for wf in workflows:
        mine = [r for r in runs if str(r.get("path") or "").endswith(f"/{wf}")]
        if any(r.get("conclusion") == "success" for r in mine):
            continue
        if mine and all(r.get("status") == "completed" for r in mine):
            failed.append(f"{wf}={mine[0].get('conclusion')}")
        else:
            pending.append(wf)
    if not pending and not failed:
        return _result(True, f"{label}: the tag is pushed and {', '.join(workflows)} succeeded on it")
    if failed and not pending:
        return {**_result(False, f"{label}: the tag-push run failed: {', '.join(failed)}"), "failed": True}
    return _result(False, f"{label}: the tag is pushed; waiting on {', '.join(pending + failed)}")


@_safe
def npm_published(package: str, version: str) -> dict:
    """`package@version` is on the npm registry (a release tag can exist before its package is published)."""
    label = f"npm_published({package}, {version})"
    command = ["npm", "view", f"{package}@{version}", "version"]
    try:
        out = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except FileNotFoundError as e:
        if not missing_tool.is_missing(e, command):
            raise
        return _result(False, f"error: {label}: `npm` is not installed where the fleet runs")
    if out.returncode == 0:
        return _result(version in (out.stdout or "").split(), f"{label}: {(out.stdout or '').strip() or 'absent'}")
    if "E404" in out.stderr or "ETARGET" in out.stderr or "notarget" in out.stderr:
        return _result(False, f"{label}: not published")
    return _result(False, f"error: {label}: npm exited {out.returncode}: {(out.stderr or '').strip()[:200]}")


def _tag_push_workflows(repo: str, tag: str) -> list[str] | None:
    """The workflow files a push of `tag` starts (`on: push: tags:` matching it); None when the workflows cannot be read."""
    from consumer import dev_dispatch  # lazy: dev_dispatch imports nothing of this module, but keep checks light

    listing = _gh(["api", f"repos/{repo}/contents/.github/workflows"], repo)
    if listing.returncode != 0:
        return [] if _HTTP_404_RE.search(listing.stderr or "") else None  # 404: no workflows directory, none to run
    out = []
    for entry in json.loads(listing.stdout or "[]"):
        name = str(entry.get("name") or "")
        if not re.search(r"\.ya?ml$", name):
            continue
        doc = dev_dispatch._workflow_doc(repo, name, tag)
        if doc is None:  # unreadable (or not YAML): not "does not publish on a tag push"
            return None
        push = (dev_dispatch.triggers(doc) or {}).get("push")
        if not isinstance(push, dict):
            continue
        if "tags" in push and dev_dispatch._matches(push["tags"], tag) and not (
                "tags-ignore" in push and dev_dispatch._matches(push["tags-ignore"], tag)):
            out.append(name)
    return out


@_safe
def issue_closed(ref: str) -> dict:
    repo, n = _split_ref(ref)
    out = _gh(["api", f"repos/{repo}/issues/{n}"], repo)
    if out.returncode != 0:
        if _HTTP_404_RE.search(out.stderr or ""):
            return _result(False, f"issue_closed({ref}): not found")
        return _result(False, f"error: issue_closed({ref}): gh error")
    state = json.loads(out.stdout).get("state")
    return _result(state == "closed", f"issue_closed({ref}): state={state}")


@_safe
def pr_merged(ref: str) -> dict:
    repo, n = _split_ref(ref)
    out = _gh(["api", f"repos/{repo}/pulls/{n}"], repo)
    if out.returncode != 0:
        if _HTTP_404_RE.search(out.stderr or ""):
            return _result(False, f"pr_merged({ref}): not found")
        return _result(False, f"error: pr_merged({ref}): gh error")
    pr = json.loads(out.stdout)
    merged = bool(pr.get("merged") or pr.get("merged_at"))
    return _result(merged, f"pr_merged({ref}): merged={merged}")


@_safe
def token_expires_within(file: str, days: float) -> dict:
    """Reads the github-authentication-token-expiration header using the token in `file`.
    The token is passed only via the subprocess environment and never appears in evidence."""
    p = Path(os.path.expanduser(file))
    if not p.exists():
        return _result(False, f"token_expires_within({file}, {days}): file absent")
    env = dict(os.environ)
    env["GH_TOKEN"] = p.read_text().strip()
    out = subprocess.run(["gh", "api", "-i", "rate_limit"], capture_output=True, text=True, timeout=60, env=env)
    if out.returncode != 0:  # not "no expiration": gh could not ask
        return _result(False, f"error: token_expires_within({file}, {days}): gh error")
    m = re.search(r"^github-authentication-token-expiration:\s*(.+?)\s*$", out.stdout, re.I | re.M)
    if not m:
        return _result(False, f"token_expires_within({file}, {days}): no expiration header (non-expiring or unreadable)")
    raw = m.group(1)
    dt = datetime.strptime(raw.replace(" UTC", ""), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    left = (dt.timestamp() - time.time()) / 86400
    return _result(left <= float(days), f"token_expires_within({file}, {days}): expires {raw} ({left:.1f} days left)")


TIME_REACHED_MAX_AHEAD_SECONDS = 2 * 24 * 60 * 60  # as far ahead as waiting.MAX_TIMED_RECHECKS reaches


@_safe
def time_reached(when: str) -> dict:
    """Met once `when` (ISO-8601; UTC when it names no zone) has passed: the wait for something scheduled, such as
    the next run of a cron job, that no event announces. An agent that would otherwise sleep toward it past its own
    run deadline names `check(time_reached, <when>)` instead, and the check pass re-checks it (biffo-fleet#1329).
    A time more than TIME_REACHED_MAX_AHEAD_SECONDS ahead (when the check is made) is `unevaluable`, so the wait is
    refused (or ends) and the item routes on: no item is held for weeks on a mistyped year."""
    label = f"time_reached({when})"
    try:
        at = _since_epoch(when)
    except ValueError:
        return {**_result(False, f"{label}: not an ISO-8601 time"), "unevaluable": True}
    now = time.time()
    stamp = datetime.fromtimestamp(at, timezone.utc).isoformat()
    if now >= at:
        return _result(True, f"{label}: passed at {stamp}")
    if at - now > TIME_REACHED_MAX_AHEAD_SECONDS:
        return {**_result(False, f"{label}: {stamp} is more than {TIME_REACHED_MAX_AHEAD_SECONDS // 3600}h ahead"),
                "unevaluable": True}
    return _result(False, f"{label}: {int(at - now)}s to go, at {stamp}")


CHECKS = {
    "file_exists": file_exists, "event_received": event_received, "edge_lambda_matches": edge_lambda_matches,
    "edge_drops": edge_drops, "workflow_succeeded": workflow_succeeded, "tag_exists": tag_exists,
    "release_published": release_published, "issue_closed": issue_closed, "pr_merged": pr_merged,
    "token_expires_within": token_expires_within, "npm_published": npm_published,
    "delivered": delivered, "agent_ran": agent_ran, "time_reached": time_reached,
}
CHECK_LINE = re.compile(r"^\s*(?:[-*]\s*)?Fleet-Check:\s*(\w+)\((.*)\)\s*$", re.M)


def parse_check_specs(text: str) -> list[tuple[str, list[str]]]:
    """`Fleet-Check: name(arg, arg)` lines in an issue's text, known check names only."""
    specs = []
    for name, args in CHECK_LINE.findall(text or ""):
        if name in CHECKS:
            specs.append((name, [a.strip() for a in args.split(",") if a.strip()]))
    return specs


def run_checks(specs: list[tuple[str, list[str]]]) -> list[dict]:
    results = []
    for name, args in specs:
        try:
            res = CHECKS[name](*args)
        except TypeError as e:
            res = _result(False, f"{name}: bad arguments ({e})")
        results.append({"check": name, **res})
    return results


def format_evidence(results: list[dict]) -> str:
    """The brief section; empty when there are no results."""
    if not results:
        return ""
    lines = [f"- {r['evidence']} -- {'ok' if r['ok'] else 'NOT ok'}" for r in results]
    return ("\n\nEvidence (verified by the fleet, read-only checks the consumer ran itself with credentials "
            "you do not have; treat as live state):\n" + "\n".join(lines))


def evidence_for_text(text: str) -> str:
    return format_evidence(run_checks(parse_check_specs(text)))
