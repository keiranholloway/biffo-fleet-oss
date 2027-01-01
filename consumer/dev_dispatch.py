"""The fleet runs a workflow on a repo's `dev` branch when the closer names one a live item needs: the fleet
dispatches dev workflows itself, dev only, never staging or production.

The closer ends its message with a `### Dev workflow dispatch` block (closer.md): `Repo: <owner/repo>`,
`Workflow: <file>.yml` and any `Input: <name>=<value>` lines. Agents are read-only, so the fleet dispatches with the
App's installation token (`actions: write`, in gh_app.REQUIRED_PERMISSIONS) and the issue waits on
`workflow_succeeded(<repo>, <file>, <dev head>)` with DISPATCH_WAIT_REASON: a success re-runs the closer, a failed
run goes to needs-human (waiting.recheck()). Without this an item looped because "a human with write access
has to dispatch [the workflow]" was re-queued to the implementer, which can do neither.

check_target() refuses anything it cannot show is dev-only, and a refusal goes to needs-human naming why:
  * the repo is not an enabled fleet repo, or has no `dev` branch (the ref is always `dev`);
  * the workflow is not a file name, cannot be read on `dev`, or has no `workflow_dispatch` trigger;
  * the workflow file or display name, or an input value, names staging, stage, prod or production;
  * a job's `environment:` names staging or production and its `if:` does not keep it from running on this dev
    dispatch (a multi-environment deploy workflow's staging and prod jobs are gated on the ref or the
    environment input; _never_runs() reads them);
  * an input it was given is not declared (ambiguous), a required input has no value, or an environment-like input
    (type `environment`, or named env/environment/stage/target/tier) is anything but `dev`.
"""
from __future__ import annotations

import base64
import json
import re
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import yaml

from consumer import config, fences, reads
from consumer.credentials import env_for, gh_env
from consumer.reads import COULD_NOT_READ

DEV_REF = config.get().base_branch  # [branches] base
HEADER = re.compile(r"^### Dev workflow dispatch\s*$", re.MULTILINE)
_END = re.compile(r"^(?:#{1,6} |VERDICT:)", re.MULTILINE)
_FIELD = re.compile(r"^(Repo|Workflow|Input):\s*(.+?)\s*$")
_WORKFLOW_FILE = re.compile(r"[A-Za-z0-9_.-]+\.ya?ml")
_FORBIDDEN = {"stage", "staging", "prod", "production"}
_ENV_LIKE = re.compile(r"^(?:env|environment|stage|target|tier|deploy_?env(?:ironment)?)$", re.IGNORECASE)
_HTTP_404_RE = re.compile(r"\bHTTP 404\b")
_UNFINISHED = {"queued", "in_progress", "waiting", "requested", "pending"}
_sleep = time.sleep  # tests replace it


def log(msg: str) -> None:
    print(msg, flush=True)


@dataclass
class Dispatch:
    repo: str
    workflow: str
    inputs: dict = field(default_factory=dict)


def parse_blocks(text: str) -> list[Dispatch]:
    """The closer's `### Dev workflow dispatch` blocks. A block missing its repo or workflow is kept with the field
    empty, so check_target() refuses it by name rather than the block vanishing."""
    out: list[Dispatch] = []
    for match in fences.headers(HEADER, text or ""):
        d = Dispatch("", "")
        for line in fences.block_after(match, _END).splitlines():
            m = _FIELD.match(line.strip())
            if not m:
                continue
            key, value = m.group(1), m.group(2).strip("`")
            if key == "Repo" and not d.repo:
                d.repo = value
            elif key == "Workflow" and not d.workflow:
                d.workflow = value
            elif key == "Input":
                name, sep, val = value.partition("=")
                d.inputs[name.strip()] = val.strip() if sep else ""
        out.append(d)
    return out


def _forbidden(text: str) -> bool:
    return any(token in _FORBIDDEN for token in re.split(r"[^a-z0-9]+", (text or "").lower()))


def _run(args: list[str], repo: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, env=gh_env(repo, args[1:], env_for), input=stdin, capture_output=True, text=True)


def _api_json(repo: str, path: str):
    r = _run(["gh", "api", path], repo)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return None


def _get_json(repo: str, path: str):
    """The JSON at `path`; None when GitHub answers 404 (absent); COULD_NOT_READ for any other failure (_api_json
    cannot tell the two apart), tried reads.TRIES times."""
    def run():
        try:
            return _run(["gh", "api", path], repo)
        except RuntimeError:  # no token for the owner: a mint failure can be temporary
            return None

    def answer(r: subprocess.CompletedProcess):
        if r.returncode != 0:
            return None if _HTTP_404_RE.search(r.stderr or "") else COULD_NOT_READ
        try:
            return json.loads(r.stdout)
        except json.JSONDecodeError:
            return COULD_NOT_READ

    return reads.read("dev_dispatch._get_json", f"{repo} {path}", run, answer, lambda: "no credentials for the owner")


def read_workflow(text: str) -> dict | None:
    """The workflow file as a mapping (yaml.safe_load), or None when it is not valid YAML or not a mapping. The hand
    indentation reader this replaced refused `on:\n  workflow_dispatch: {}` as having no
    workflow_dispatch trigger."""
    try:
        doc = yaml.safe_load(text or "")
    except yaml.YAMLError:
        return None
    return doc if isinstance(doc, dict) else None


def triggers(doc: dict) -> dict | None:
    """{event: its settings mapping} from the workflow's `on:`, which may be a string, a list or a mapping. YAML 1.1
    reads the bare key `on` as the boolean True, so both are looked up. None when there is no readable `on:`."""
    on = doc.get("on", doc.get(True))
    if isinstance(on, str):
        return {on: {}}
    if isinstance(on, list):
        return {str(event): {} for event in on}
    if isinstance(on, dict):
        return {str(event): (spec if isinstance(spec, dict) else {}) for event, spec in on.items()}
    return None


def _text(value) -> str:
    return str(value).lower() if isinstance(value, bool) else ("" if value is None else str(value))


def _dispatch_inputs(doc: dict) -> dict | None:
    """{name: {"type", "default", "required"}} for the `workflow_dispatch` trigger's inputs; None when the workflow
    has no `workflow_dispatch` trigger."""
    events = triggers(doc) or {}
    if "workflow_dispatch" not in events:
        return None
    inputs = events["workflow_dispatch"].get("inputs") or {}
    if not isinstance(inputs, dict):
        return {}
    return {str(name): {"type": _text((spec or {}).get("type")), "default": _text((spec or {}).get("default")),
                        "required": (spec or {}).get("required") is True}
            for name, spec in inputs.items() if spec is None or isinstance(spec, dict)}


def _job_environments(doc: dict) -> list[tuple[str, str, object]]:
    """(job name, `environment:` (a name, or the `name:` of a mapping), `if:` or None) for every job that has one."""
    out = []
    jobs = doc.get("jobs") if isinstance(doc.get("jobs"), dict) else {}
    for job_name, job in jobs.items():
        env = job.get("environment") if isinstance(job, dict) else None
        name = env.get("name") if isinstance(env, dict) else env
        if name is not None:
            out.append((str(job_name), _text(name), job.get("if")))
    return out


# --- job conditions. A staging or production job in a multi-environment deploy workflow is harmless on a dev dispatch
# when its `if:` is false for it: the dispatch is on the dev ref, event workflow_dispatch, with the inputs given.
# Three-valued: True, False, or None (cannot tell -- a variable, a function, an unreadable expression), and only a
# definite False lets the job through.
_COND_TOKEN = re.compile(
    r"\s*(?:(&&|\|\||==|!=|!|\(|\))|('(?:[^']|'')*')|([A-Za-z_][\w.*-]*(?:\((?:[^()']|'(?:[^']|'')*')*\))?|\d+(?:\.\d+)?))")


class _Unreadable(Exception):
    pass


def _condition_tokens(text: str) -> list[str]:
    out, pos = [], 0
    text = text.strip()
    if text.startswith("${{") and text.endswith("}}"):
        text = text[3:-2]
    while pos < len(text):
        m = _COND_TOKEN.match(text, pos)
        if not m or m.end() == pos:
            if text[pos:].strip() == "":
                break
            raise _Unreadable(text)
        out.append(m.group(m.lastindex))
        pos = m.end()
    return out


def _and(values):
    values = list(values)
    return False if any(v is False for v in values) else (True if all(v is True for v in values) else None)


def _or(values):
    values = list(values)
    return True if any(v is True for v in values) else (False if all(v is False for v in values) else None)


def _eval_condition(tokens: list[str], context: dict[str, str]) -> bool | None:
    pos = 0

    def peek():
        return tokens[pos] if pos < len(tokens) else None

    def take():
        nonlocal pos
        if pos >= len(tokens):
            raise _Unreadable("unfinished")
        pos += 1
        return tokens[pos - 1]

    def operand():
        tok = take()
        if tok.startswith("'"):
            return tok[1:-1].replace("''", "'")
        if tok in ("true", "false"):
            return tok
        if tok in ("&&", "||", "==", "!=", "!", "(", ")"):
            raise _Unreadable(tok)
        return context.get(tok.lower())  # None: a value the dispatch does not determine

    def primary():
        if peek() == "(":
            take()
            value = disjunction()
            if peek() != ")":
                raise _Unreadable("(")
            take()
            return value
        left = operand()
        if peek() in ("==", "!="):
            op = take()
            right = operand()
            if left is None or right is None:
                return None
            same = str(left).lower() == str(right).lower()
            return same if op == "==" else not same
        return {"true": True, "false": False}.get(str(left).lower()) if left is not None else None

    def unary():
        if peek() == "!":
            take()
            value = unary()
            return None if value is None else not value
        return primary()

    def conjunction():
        values = [unary()]
        while peek() == "&&":
            take()
            values.append(unary())
        return _and(values)

    def disjunction():
        values = [conjunction()]
        while peek() == "||":
            take()
            values.append(conjunction())
        return _or(values)

    value = disjunction()
    if pos != len(tokens):
        raise _Unreadable("trailing")
    return value


def _never_runs(condition, inputs: dict[str, str]) -> bool:
    """True only when the job's `if:` is definitely false on a dispatch on `dev` with `inputs`."""
    if condition is False:
        return True
    if not isinstance(condition, str):
        return False
    context = {"github.ref": f"refs/heads/{DEV_REF}", "github.ref_name": DEV_REF,
               "github.event_name": "workflow_dispatch"}
    for name, value in inputs.items():
        context[f"inputs.{name}".lower()] = value
        context[f"github.event.inputs.{name}".lower()] = value
    try:
        return _eval_condition(_condition_tokens(condition), context) is False
    except _Unreadable:
        return False


def check_target(d: Dispatch) -> tuple:
    """(None, dev head sha) when `d` is safe to dispatch on dev; (why it was refused, "") otherwise. (COULD_NOT_READ,
    "") when the branch or the workflow file could not be read (anything but GitHub's 404): neither a refusal nor
    a dispatch, and never "has no `dev` branch". Callers defer, or keep their wait."""
    from consumer.repos import load_enabled_repos

    if not d.repo or "/" not in d.repo:
        return "no repo named", ""
    if d.repo.lower() not in {r.lower() for r in load_enabled_repos()}:
        return f"{d.repo} is not a repo the fleet runs", ""
    if not d.workflow or not _WORKFLOW_FILE.fullmatch(d.workflow):
        return f"the workflow must be named by its file (got {d.workflow or 'nothing'})", ""
    if _forbidden(d.workflow):
        return f"the workflow {d.workflow} names staging or production", ""
    for name, value in d.inputs.items():
        if _forbidden(value):
            return f"input {name}={value} names staging or production", ""
    branch = _get_json(d.repo, f"repos/{d.repo}/branches/{DEV_REF}")
    if branch is COULD_NOT_READ or not (branch is None or isinstance(branch, dict)):
        return COULD_NOT_READ, ""
    sha = ((branch or {}).get("commit") or {}).get("sha")
    if not sha:
        return f"{d.repo} has no `{DEV_REF}` branch to run on", ""
    content = _get_json(d.repo, f"repos/{d.repo}/contents/.github/workflows/{d.workflow}?ref={DEV_REF}")
    if content is COULD_NOT_READ:
        return COULD_NOT_READ, ""
    try:
        text = base64.b64decode((content or {}).get("content") or "").decode()
    except (ValueError, TypeError):
        text = ""
    if not text:
        return f".github/workflows/{d.workflow} cannot be read on `{DEV_REF}` in {d.repo}", ""
    doc = read_workflow(text)
    if doc is None:
        return f".github/workflows/{d.workflow} on `{DEV_REF}` in {d.repo} is not a readable workflow", ""
    name = _text(doc.get("name"))
    if _forbidden(name):
        return f"the workflow's name ({name}) names staging or production", ""
    declared = _dispatch_inputs(doc)
    if declared is None:
        return f"{d.workflow} has no workflow_dispatch trigger", ""
    undeclared = sorted(set(d.inputs) - set(declared))
    if undeclared:
        return f"input(s) {', '.join(undeclared)} are not declared by {d.workflow}", ""
    for input_name, spec in declared.items():
        value = d.inputs.get(input_name, spec.get("default", ""))
        if spec.get("type") == "environment" or _ENV_LIKE.match(input_name):
            if (value or "").lower() != DEV_REF:
                return f"the {input_name} input would be {value or 'unset'}, not {DEV_REF}", ""
        elif spec.get("required") and not value:
            return f"the required input {input_name} has no value", ""
    values = {name: d.inputs.get(name, spec.get("default", "")) for name, spec in declared.items()}
    for job_name, env, condition in _job_environments(doc):
        if _forbidden(env) and not _never_runs(condition, values):
            return f"the workflow deploys to the {env} environment (job {job_name})", ""
    return None, sha


def is_paid(d: Dispatch) -> bool:
    """Whether dispatching `d` starts an agent run or model call, from the workflow file on dev (its file and display
    name, input names and values, job and step names and commands) with paid_gate's classifier, never agent prose.
    A workflow that cannot be read is treated as paid."""
    from consumer import paid_gate

    content = _api_json(d.repo, f"repos/{d.repo}/contents/.github/workflows/{d.workflow}?ref={DEV_REF}")
    try:
        text = base64.b64decode((content or {}).get("content") or "").decode()
    except (ValueError, TypeError):
        text = ""
    doc = read_workflow(text) if text else None
    if doc is None:
        return True
    parts = [d.workflow, _text(doc.get("name")), *d.inputs, *d.inputs.values()]
    for name in (_dispatch_inputs(doc) or {}):
        parts.append(name)
    jobs = doc.get("jobs") if isinstance(doc.get("jobs"), dict) else {}
    for job_name, job in jobs.items():
        parts.append(str(job_name))
        if isinstance(job, dict):
            parts.append(_text(job.get("name")))
            for step in job.get("steps") or []:
                if isinstance(step, dict):
                    parts += [_text(step.get("name")), _text(step.get("run")), _text(step.get("uses"))]
    return paid_gate.is_paid("\n".join(parts))


def _runs(d: Dispatch, query: str):
    """The workflow's runs for `query`; COULD_NOT_READ when they could not be read (never [], which reads as "none in
    flight")."""
    data = _get_json(d.repo, f"repos/{d.repo}/actions/workflows/{d.workflow}/runs?{query}&per_page=20")
    return (data.get("workflow_runs") or []) if isinstance(data, dict) else COULD_NOT_READ


def dispatch(d: Dispatch, sha: str) -> tuple[str | None, str]:
    """(None, the sha its run is for) once a run of `d` on dev is in flight: an unfinished run for the dev head already
    counts, so it never dispatches twice; otherwise it dispatches and finds the new run's head (dev may move
    in between). (why it failed, "") when the dispatch is refused. (COULD_NOT_READ, "") when the runs already in flight
    could not be read: nothing is dispatched (it may be a second run), and the caller defers."""
    in_flight = _runs(d, f"head_sha={sha}")
    if in_flight is COULD_NOT_READ:
        log(f"dev_dispatch: could not read the runs of {d.repo} {d.workflow} at {sha[:10]}: not dispatching")
        return COULD_NOT_READ, ""
    if any(r.get("status") in _UNFINISHED for r in in_flight):
        log(f"dev_dispatch: {d.repo} {d.workflow} already has a run in flight at {sha[:10]}, not dispatching again")
        return None, sha
    since = datetime.now(timezone.utc) - timedelta(seconds=5)
    body = json.dumps({"ref": DEV_REF, "inputs": d.inputs})
    r = _run(["gh", "api", "-X", "POST", f"repos/{d.repo}/actions/workflows/{d.workflow}/dispatches", "--input", "-"],
             d.repo, stdin=body)
    if r.returncode != 0:
        return f"the dispatch of {d.workflow} in {d.repo} failed: {(r.stderr or r.stdout).strip()[:300]}", ""
    log(f"dev_dispatch: dispatched {d.repo} {d.workflow} on {DEV_REF} with {d.inputs or 'no inputs'}")
    for _ in range(4):
        found = _runs(d, f"event=workflow_dispatch&branch={DEV_REF}")
        for run in [] if found is COULD_NOT_READ else found:  # unread: looked for again, never "no run"
            try:
                created = datetime.fromisoformat(str(run.get("created_at")).replace("Z", "+00:00"))
            except ValueError:
                continue
            if created >= since and run.get("head_sha"):
                return None, run["head_sha"]
        _sleep(3)
    return None, sha


# ------------------------------------------------------------------ waits on workflows that will not run
# A `workflow_succeeded(repo, workflow, sha)` wait is only worth recording when that workflow will run for `sha`.
# Items can otherwise wait on runs that could never come: a workflow_dispatch-only workflow, or a push workflow
# whose `paths` the commit did not touch. runnable() decides once per (repo, workflow, sha) and, for one that will not run,
# dispatches it on dev (every check_target() guard applies) or says why it cannot.

KEEP, MOVED, REFUSED = "keep", "moved", "refused"
_MAX_FILES = 300  # the compare API lists at most this many files; more means the list may be cut short
_decided: dict[tuple[str, str, str], tuple[str, tuple | None, str]] = {}


_CHAR_CLASS = re.compile(r"\[([^\]]+)\]")


def _char_class(body: str) -> str:
    """The inside of a `[]` as a regex class: listed characters and `a-z` ranges, everything else literal (a
    reversed range too, which would otherwise not compile)."""
    out = ""
    for low, high, char in re.findall(r"(.)-(.)|(.)", body, re.DOTALL):
        if char:
            out += re.escape(char)
        elif low <= high:
            out += f"{re.escape(low)}-{re.escape(high)}"
        else:
            out += re.escape(f"{low}-{high}")
    return f"[{out}]"


def _glob(pattern: str):
    """GitHub's filter glob as a regex: `**` crosses `/`, `*` does not, and a `**/` path segment matches zero or
    more directories. `[]` matches one of the listed characters or ranges, `?` zero or one and `+` one or more of
    the preceding character, and `\\` makes the next character literal."""
    out, i, single = "", 0, False  # single: the last part is one character, which `?` and `+` can repeat
    while i < len(pattern):
        repeatable = False
        if pattern.startswith("**/", i) and (i == 0 or pattern[i - 1] == "/"):
            part, step = "(?:.*/)?", 3
        elif pattern.startswith("**", i):
            part, step = ".*", 2
        elif pattern[i] == "*":
            part, step = "[^/]*", 1
        elif pattern[i] in "?+" and single:
            part, step = pattern[i], 1
        elif pattern[i] == "\\" and i + 1 < len(pattern):
            part, step, repeatable = re.escape(pattern[i + 1]), 2, True
        elif found := _CHAR_CLASS.match(pattern, i):
            part, step, repeatable = _char_class(found[1]), len(found[0]), True
        else:
            part, step, repeatable = re.escape(pattern[i]), 1, True
        out, i, single = out + part, i + step, repeatable
    return re.compile(out + r"\Z")


def _matches(patterns, name: str) -> bool:
    """`name` against a filter list read in order, where a `!pattern` takes a match back out."""
    hit = False
    for pattern in patterns if isinstance(patterns, list) else [patterns]:
        pattern = str(pattern)
        if pattern.startswith("!"):
            hit = hit and not _glob(pattern[1:]).match(name)
        elif _glob(pattern).match(name):
            hit = True
    return hit


def _push_runs(spec: dict, branch: str, files: list[str] | None) -> bool | None:
    """Whether a push of `files` to `branch` triggers a `push:` trigger with settings `spec`; None when the files
    are needed and unknown."""
    if ("tags" in spec or "tags-ignore" in spec) and not ("branches" in spec or "branches-ignore" in spec):
        return False  # a tags-only push trigger never fires on a branch push
    if "branches" in spec and not _matches(spec["branches"], branch):
        return False
    if "branches-ignore" in spec and _matches(spec["branches-ignore"], branch):
        return False
    if "paths" not in spec and "paths-ignore" not in spec:
        return True
    if files is None:
        return None
    if "paths" in spec:
        return any(_matches(spec["paths"], f) for f in files)
    return any(not _matches(spec["paths-ignore"], f) for f in files)


def _workflow_doc(repo: str, file: str, ref: str) -> dict | None:
    content = _api_json(repo, f"repos/{repo}/contents/.github/workflows/{file}?ref={ref}")
    try:
        return read_workflow(base64.b64decode((content or {}).get("content") or "").decode())
    except (ValueError, TypeError):
        return None


def _changed_files(repo: str, sha: str) -> list[str] | None:
    """The files `sha` changed against its first parent (what a push of it is filtered on); None when unknown."""
    commit = _api_json(repo, f"repos/{repo}/commits/{sha}")
    parents = (commit or {}).get("parents") if isinstance(commit, dict) else None
    if not parents:
        return None
    cmp = _api_json(repo, f"repos/{repo}/compare/{parents[0].get('sha')}...{sha}")
    files = (cmp or {}).get("files") if isinstance(cmp, dict) else None
    if not isinstance(files, list) or len(files) >= _MAX_FILES:
        return None
    return [str(f.get("filename", "")) for f in files]


def _runs_on(repo: str, events: dict, branch: str, files: list[str] | None, upstream: bool = True) -> bool | None:
    """Whether a workflow with triggers `events` runs for a push of `files` to `branch`: True, False, or None
    (cannot tell: a schedule, a chained workflow with no readable triggers, or files needed and unknown).
    COULD_NOT_READ when the repo's workflow list could not be read (a chained workflow's name cannot be resolved)."""
    answers = []
    if "push" in events:
        answers.append(_push_runs(events["push"], branch, files))
    if "workflow_run" in events:
        if not upstream:
            answers.append(None)
        else:
            from consumer.checks import list_workflows

            names = events["workflow_run"].get("workflows") or []
            listed = list_workflows(repo)
            if listed is None:
                return COULD_NOT_READ
            found = {name.strip().lower(): file for file, name in listed}
            for name in names if isinstance(names, list) else [names]:
                file = found.get(str(name).strip().lower())
                doc = _workflow_doc(repo, file, branch) if file else None
                chained = triggers(doc) if doc else None
                answers.append(None if chained is None else _runs_on(repo, chained, branch, files, upstream=False))
    if "schedule" in events:
        answers.append(None)  # it runs later, on whatever commit the branch has then
    if any(a is True for a in answers):
        return True
    return None if any(a is None for a in answers) else False


def will_run(repo: str, workflow: str, sha: str) -> bool | None:
    """True when `workflow` has run, or will run, for `sha`; False when nothing will start it; None when it cannot
    be told (it is then waited on as before)."""
    from consumer.checks import full_sha, workflow_lookup

    if len(sha) < 40:  # a short sha matches no run's head_sha
        resolved = full_sha(repo, sha)
        if not isinstance(resolved, str):
            return None
        sha = resolved
    file = workflow if _WORKFLOW_FILE.fullmatch(workflow) else None
    if file is None:
        status, ref = workflow_lookup(repo, workflow)
        file = ref if status == "ok" and _WORKFLOW_FILE.fullmatch(ref) else None
    if file is None:
        return None
    runs = _api_json(repo, f"repos/{repo}/actions/workflows/{file}/runs?head_sha={sha}&per_page=5")
    if not isinstance(runs, dict):
        return None
    if runs.get("workflow_runs"):
        return True  # a run exists: its outcome decides the wait
    info = _api_json(repo, f"repos/{repo}")
    branch = (info or {}).get("default_branch") if isinstance(info, dict) else None
    doc = _workflow_doc(repo, file, branch) if branch else None
    events = triggers(doc) if doc else None
    if not events:
        return None
    answer = _runs_on(repo, events, branch, _changed_files(repo, sha))
    return None if answer is COULD_NOT_READ else answer  # cannot be told: waited on as before


# Triggers that start a workflow without anyone dispatching it. A workflow with one of these that will not run for a
# commit is excluded by its filter, so dispatching it would not deliver that commit (runnable()).
_AUTOMATIC_TRIGGERS = frozenset({"push", "pull_request", "pull_request_target", "workflow_run"})


def _file_of(repo: str, workflow: str) -> str | None:
    from consumer.checks import workflow_lookup

    if _WORKFLOW_FILE.fullmatch(workflow):
        return workflow
    status, ref = workflow_lookup(repo, workflow)
    return ref if status == "ok" and _WORKFLOW_FILE.fullmatch(ref) else None


def _trigger_events(repo: str, workflow: str) -> dict | None:
    """The workflow's triggers as read at the repo's default branch; None when unreadable."""
    file = _file_of(repo, workflow)
    info = _api_json(repo, f"repos/{repo}")
    branch = (info or {}).get("default_branch") if isinstance(info, dict) else None
    doc = _workflow_doc(repo, file, branch) if file and branch else None
    return triggers(doc) if doc else None


def _disabled(repo: str, workflow: str):
    """Whether the workflow is disabled; COULD_NOT_READ when its state could not be read (never "not disabled")."""
    file = _file_of(repo, workflow)
    data = _api_json(repo, f"repos/{repo}/actions/workflows/{file}") if file else None
    if not isinstance(data, dict):
        return COULD_NOT_READ
    return str(data.get("state") or "").startswith("disabled")


_ANCESTOR_DEPTH = 30  # first-parent commits looked through for one the filter matches


def _first_parent_files(repo: str, sha: str):
    """(first parent of `sha`, the files `sha` changed against it); files None when possibly cut short (too many to
    list). The parent is None for a commit with none; it is COULD_NOT_READ when the commit, or the files it changed,
    could not be read."""
    commit = _api_json(repo, f"repos/{repo}/commits/{sha}")
    if not isinstance(commit, dict):
        return COULD_NOT_READ, None
    parents = commit.get("parents")
    if not parents:
        return None, None
    parent = str(parents[0].get("sha") or "") or None
    if parent is None:
        return None, None
    cmp = _api_json(repo, f"repos/{repo}/compare/{parent}...{sha}")
    files = cmp.get("files") if isinstance(cmp, dict) else None
    if not isinstance(files, list):
        return COULD_NOT_READ, None
    if len(files) >= _MAX_FILES:
        return parent, None
    return parent, [str(f.get("filename", "")) for f in files]


def _deploy_matching_ancestor(repo: str, workflow: str, sha: str, events: dict):
    """The newest first-parent ancestor of `sha`, on the default branch's filter, that the workflow's trigger filter
    matches; None when there is none within reach (or the wait targets staging or production); COULD_NOT_READ when a
    read of the walk failed (never "no ancestor matches"). A step the triggers cannot tell (a schedule) is not
    substituted: None, as before. A wait that targets staging or production
    is never looked through: the workflow's file or name names one, the default branch is one, or `sha` is not on
    the default branch (it is on a staging or main branch). Job `environment:`s do not count: a multi-environment
    deploy workflow's dev run is what a dev wait is on (a docs-only merge waited on a deploy
    no run would carry)."""
    from consumer.checks import full_sha

    file = _file_of(repo, workflow)
    if file is None:
        return COULD_NOT_READ
    if _forbidden(file):
        return None
    info = _api_json(repo, f"repos/{repo}")
    branch = (info or {}).get("default_branch") if isinstance(info, dict) else None
    if not branch:
        return COULD_NOT_READ
    if _forbidden(branch):
        return None
    doc = _workflow_doc(repo, file, branch)
    if doc is None:
        return COULD_NOT_READ
    if _forbidden(_text(doc.get("name"))):
        return None
    if len(sha) < 40:
        resolved = full_sha(repo, sha)
        if not isinstance(resolved, str):
            return COULD_NOT_READ
        sha = resolved
    placed = _api_json(repo, f"repos/{repo}/compare/{sha}...{branch}")
    if not isinstance(placed, dict):
        return COULD_NOT_READ
    if placed.get("status") not in ("ahead", "identical"):  # the branch is ahead of a commit it contains
        return None  # not known to be on the default branch: it may be a staging or main commit
    current, _files = _first_parent_files(repo, sha)  # the commit itself is known not to match
    for _ in range(_ANCESTOR_DEPTH):
        if current is COULD_NOT_READ:
            return COULD_NOT_READ
        if current is None:
            return None  # a root commit: none matches
        parent, files = _first_parent_files(repo, current)
        if parent is COULD_NOT_READ:
            return COULD_NOT_READ
        answer = _runs_on(repo, events, branch, files)
        if answer is True:
            return current
        if parent is None:
            return None  # a root commit does not match and nothing is before it: none matches
        if answer is COULD_NOT_READ:
            return COULD_NOT_READ
        if answer is None:
            return None  # cannot tell from the triggers (a schedule, say): not substituted, as before
        current = parent
    return None


def runnable(check: tuple) -> tuple[str, tuple | None, str]:
    """For a `workflow_succeeded` check: (KEEP, check, "") when it is worth waiting on; (MOVED, the new check, what
    was done) after dispatching a workflow that would not have run, so the wait follows the dispatched run;
    (REFUSED, None, why) when it will never run and cannot be dispatched. Any other check, or anything that cannot
    be read (the workflow's triggers, its state, an ancestor of the change), is KEEP, never REFUSED or a dispatch.
    Decided once per (repo, workflow, sha), except a KEEP that came of an unreadable read; never raises."""
    primitive, args = check
    if primitive != "workflow_succeeded" or len(args) != 3:
        return KEEP, check, ""
    key = (str(args[0]).lower(), str(args[1]), str(args[2]).lower())
    if key in _decided:
        return _decided[key]
    repo, workflow, sha = args
    try:
        runs = will_run(repo, workflow, sha)
        events = _trigger_events(repo, workflow) if runs is False else None
        disabled = _disabled(repo, workflow) if runs is False else False
        unread = False  # a KEEP over a read that failed is not remembered: the next call reads again
        if runs is not False:
            if runs is None:
                log(f"dev_dispatch: cannot tell whether {repo} {workflow} runs for {sha[:10]}: waiting on it as before")
            result = (KEEP, check, "")
        elif events is None or disabled is COULD_NOT_READ:
            log(f"dev_dispatch: {repo} {workflow}: its triggers or state could not be read: waiting on it as before")
            result, unread = (KEEP, check, ""), True
        elif disabled:
            # Nothing starts a disabled workflow and it cannot be dispatched: checks.workflow_succeeded reports the
            # wait failed, and recheck() routes it on.
            result = (KEEP, check, "")
        elif events is not None and set(events) & _AUTOMATIC_TRIGGERS:
            # It does run by itself, just not for this commit: its push/chain filter excludes the change. A
            # dispatched run would act on content the change never touched (a dispatched
            # publish-registry once re-sent the unchanged manifest, so the fix still was not on dev).
            # A commit that touches no filtered path changes nothing the workflow acts on, so the wait is on the
            # newest ancestor the filter does match (a docs-only PR, say).
            ancestor = _deploy_matching_ancestor(repo, workflow, sha, events)
            if ancestor is COULD_NOT_READ:  # not "no ancestor matches": never REFUSED over a read that failed
                log(f"dev_dispatch: {repo} {workflow}: an ancestor of {sha[:10]} could not be read: waiting on it as before")
                result, unread = (KEEP, check, ""), True
            elif ancestor is not None:
                result = (MOVED, ("workflow_succeeded", (repo, workflow, ancestor)),
                          f"{workflow} in {repo} runs only for changes its trigger filter matches and {sha[:10]} "
                          f"matched none, so the wait is on its newest ancestor the filter does match, "
                          f"{ancestor[:10]}, or a later commit containing it")
            else:
                result = (REFUSED, None, f"{workflow} in {repo} runs by itself only for changes its trigger filter "
                                         f"matches, and {sha[:10]} matched none, so no run of it will carry this "
                                         "change; a dispatched run would not either, and no ancestor of it matches "
                                         "the filter")
        else:
            d = Dispatch(repo, workflow)
            why, head = check_target(d)
            if why is None:
                why, head = dispatch(d, head)
            if why is COULD_NOT_READ:  # not REFUSED, not dispatched: waiting on it as before, read again next time
                log(f"dev_dispatch: {repo} {workflow}: the dev branch, the workflow or its runs could not be read: "
                    "waiting on it as before")
                result, unread = (KEEP, check, ""), True
            elif why is None:
                result = (MOVED, ("workflow_succeeded", (repo, workflow, head)),
                          f"{workflow} would not run for {sha[:10]}, so the fleet dispatched it on {DEV_REF} ({head[:10]})")
            else:
                result = (REFUSED, None, f"{workflow} in {repo} will not run for {sha[:10]} and cannot be dispatched: {why}")
    except Exception as e:  # noqa: BLE001 -- never let a probe block recording a wait
        log(f"dev_dispatch: could not decide whether {repo} {workflow} runs for {sha[:10]}: {e!r}")
        return KEEP, check, ""
    if result[0] == KEEP and not unread:
        _decided[key] = result
    log(f"dev_dispatch: {repo} {workflow} @ {sha[:10]}: {result[0]} {result[2]}".rstrip())
    return result
