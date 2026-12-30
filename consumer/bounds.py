"""The bounds scanner: a deterministic, stdlib-only enumeration of every member of every
vocabulary the fleet's code can express (labels, markers, verdict tokens, event handlers,
triggers, FLEET_* knobs, agent files, check primitives), and the reader/writer for
`fleet-bounds.yml`, the manifest that is the single source of what may exist.

consumer/test_bounds.py compares scan() against the manifest and fails on any code item
missing from it and on any manifest entry no longer in the code. Growing a bound needs a
bounds-change PR with owner sign-off; shrinking is free.

Regenerate the manifest from today's code with:  python3 -m consumer.bounds --write
(only ever as part of a bounds-change PR).
"""
from __future__ import annotations

import ast
import json
import os
import re
import sys

MANIFEST_NAME = "fleet-bounds.yml"
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ADVICE = ("add it to fleet-bounds.yml through a bounds-change PR (owner sign-off), "
          "or express it with an existing member")

LABEL_SETTERS = ("transition", "apply_label")
CODE_DIRS = ("consumer", "verdict", "webhook", "bin")
CODE_SUFFIXES = (".py", ".sh", ".service", ".timer")
# Markers that exist only to de-duplicate filings/comments; every other marker carries state.
DEDUP_MARKER_BASES = frozenset({
    "prosecutor-defects", "prosecutor-remaining-scope", "remaining-scope-fork",
    "remaining-scope-pending",
    "fleet-merged-red-check", "fleet-template-routing",
})
_MARKER_RE = re.compile(r"<!--\s*/?([A-Za-z][A-Za-z0-9_-]*(?::[A-Za-z][A-Za-z0-9_-]*)?)")
_FLEET_RE = re.compile(r"\bFLEET_[A-Z][A-Z0-9_]*")
_PASS_FN_RE = re.compile(r"^(maybe_)?run_pass$|^run_.*_pass$")
# Fixed-vocabulary sections whose values are lists of strings; the dict ones are per-agent.
LIST_SECTIONS = (
    "issue_states", "labels", "state_markers", "dedup_markers",
    "agent_types", "event_handlers", "triggers", "env_knobs", "check_primitives", "fault_severities",
)
DICT_SECTIONS = ("verdict_tokens",)
NUMERIC_SECTIONS = ("max_recheck_attempts", "STALL_ESCALATE_SECONDS", "USAGE_LIMIT_DECISION_DAYS",
                    "USAGE_LIMIT_LONG_PAUSE_SECONDS")
# Numeric ceilings are policy, not scannable; values from ADR-0020 .
DEFAULT_NUMERIC = {"max_recheck_attempts": 3, "STALL_ESCALATE_SECONDS": 48 * 60 * 60,
                   "USAGE_LIMIT_DECISION_DAYS": 3, "USAGE_LIMIT_LONG_PAUSE_SECONDS": 6 * 60 * 60}


# ---------------------------------------------------------------- file walking

def _is_test(name: str) -> bool:
    return name.startswith("test_")


def _code_files(root: str, suffixes=CODE_SUFFIXES) -> list[str]:
    """Relative paths of non-test code files, sorted. Test files, this module and the
    manifest itself are not "the code" being bounded."""
    out = []
    candidates = [n for n in os.listdir(root) if n.endswith(".py") and os.path.isfile(os.path.join(root, n))]
    out.extend(candidates)
    for d in CODE_DIRS:
        base = os.path.join(root, d)
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(x for x in dirnames if x != "__pycache__" and not x.startswith("."))
            for f in filenames:
                if f.endswith(suffixes) and not _is_test(f):
                    out.append(os.path.relpath(os.path.join(dirpath, f), root))
    out = [p for p in out if not _is_test(os.path.basename(p)) and p != "consumer/bounds.py"
           and p.endswith(suffixes)]
    return sorted(set(out))


def _read(root: str, rel: str) -> str:
    with open(os.path.join(root, rel), encoding="utf-8") as fh:
        return fh.read()


def _parse(root: str, rel: str) -> ast.Module | None:
    try:
        return ast.parse(_read(root, rel))
    except (OSError, SyntaxError):
        return None


def _str_consts(node) -> list[str]:
    """String literals directly in a literal collection, or frozenset/set/tuple/list(...) of one."""
    if isinstance(node, ast.Call) and node.args and _call_name(node) in ("frozenset", "set", "tuple", "list"):
        node = node.args[0]
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return []


def _module_assigns(tree: ast.Module):
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    yield t.id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            yield node.target.id, node.value


def _call_name(call: ast.Call) -> str | None:
    f = call.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return None


def _dotted(node) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return None


# ---------------------------------------------------------------- scanners

def scan_labels(root: str) -> dict[str, set[str]]:
    """issue_states from its registry, plus `labels`:
    every label string the code may apply (setter-call literals and label constants)."""
    labels: set[str] = set()
    states: set[str] = set()
    for rel in _code_files(root, (".py",)):
        tree = _parse(root, rel)
        if tree is None:
            continue
        base = os.path.basename(rel)
        for name, value in _module_assigns(tree):
            vals = _str_consts(value)
            if not vals:
                continue
            if name.startswith("STATE_") or name.startswith("HOLD_LABEL_") or "LABEL" in name:
                labels.update(vals)
            if base == "issue_state.py" and name.startswith("STATE_"):
                states.update(vals)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) in LABEL_SETTERS:
                at = 1 if _call_name(node) == "transition" else 2  # transition(item, state)
                arg = node.args[at] if len(node.args) > at else None
                for kw in node.keywords:
                    if kw.arg in ("label", "phase", "state"):
                        arg = kw.value
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    labels.add(arg.value)
    labels |= states
    return {"issue_states": states, "labels": labels}


def scan_markers(root: str) -> dict[str, set[str]]:
    names: set[str] = set()
    files = _code_files(root)
    agents = os.path.join(root, ".claude", "agents")
    if os.path.isdir(agents):
        files += sorted(os.path.join(".claude", "agents", f) for f in os.listdir(agents) if f.endswith(".md"))
    for rel in files:
        names.update(_MARKER_RE.findall(_read(root, rel)))
    dedup = {n for n in names if n.split(":")[0] in DEDUP_MARKER_BASES}
    return {"state_markers": names - dedup, "dedup_markers": dedup}


def scan_verdict_tokens(root: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    vdir = os.path.join(root, "verdict")
    if not os.path.isdir(vdir):
        return out
    for f in sorted(os.listdir(vdir)):
        if not (f.endswith("tokens.py") and not _is_test(f)):
            continue
        agent = "prosecutor" if f == "tokens.py" else f[: -len("_tokens.py")]
        tree = _parse(root, os.path.join("verdict", f))
        if tree is None:
            continue
        for name, value in _module_assigns(tree):
            if name == "TOKENS":
                out.setdefault(agent, set()).update(_str_consts(value))
    return out


def _rules_actions(root: str) -> dict[str, list[str]]:
    """event -> handled actions, from webhook/rules.py's *HANDLED_ACTIONS constants
    (HANDLED_ACTIONS is pull_request; X_HANDLED_ACTIONS is event X)."""
    tree = _parse(root, os.path.join("webhook", "rules.py"))
    out: dict[str, list[str]] = {}
    if tree is None:
        return out
    for name, value in _module_assigns(tree):
        if name == "HANDLED_ACTIONS":
            out["pull_request"] = _str_consts(value)
        elif name.endswith("_HANDLED_ACTIONS"):
            out[name[: -len("_HANDLED_ACTIONS")].lower()] = _str_consts(value)
    return out


def scan_event_handlers(root: str) -> set[str]:
    """`event/action` pairs: the events route_message() branches on (the fall-through is
    pull_request), each crossed with the handled actions webhook/rules.py declares for it
    (`event/*` when it declares none)."""
    tree = _parse(root, os.path.join("consumer", "poll.py"))
    events: set[str] = set()
    if tree is not None:
        for fn in ast.walk(tree):
            if isinstance(fn, ast.FunctionDef) and fn.name == "route_message":
                for node in ast.walk(fn):
                    if (isinstance(node, ast.Compare) and isinstance(node.left, ast.Name)
                            and node.left.id == "event_type" and len(node.ops) == 1
                            and isinstance(node.ops[0], ast.Eq)):
                        events.update(_str_consts(node.comparators[0]))
                events.add("pull_request")
    actions = _rules_actions(root)
    out: set[str] = set()
    for ev in events:
        acts = actions.get(ev) or (actions.get(ev[:-1]) if ev.endswith("s") else None) or ["*"]
        out.update(f"{ev}/{a}" for a in acts)
    return out


def scan_triggers(root: str) -> set[str]:
    out: set[str] = set()
    for rel in _code_files(root):
        base = os.path.basename(rel)
        if rel.endswith(".service") or rel.endswith(".timer"):
            out.add(f"unit:{base}")
            continue
        if not rel.endswith(".py"):
            continue
        tree = _parse(root, rel)
        if tree is None:
            continue
        mod = rel[:-3].replace("/", ".")
        if not base.startswith("_") and any(
            isinstance(n, ast.If) and isinstance(n.test, ast.Compare) and _dotted(n.test.left) == "__name__"
            for n in tree.body
        ):
            out.add(f"entrypoint:{mod}")
        for n in tree.body:
            if isinstance(n, ast.FunctionDef) and _PASS_FN_RE.match(n.name):
                out.add(f"pass:{mod}.{n.name}")
        if base == "poll.py":
            for fn in ast.walk(tree):
                if isinstance(fn, ast.FunctionDef) and fn.name == "run":
                    for node in ast.walk(fn):
                        if isinstance(node, ast.Call) and _call_name(node) == "Thread":
                            for kw in node.keywords:
                                if kw.arg == "target" and _dotted(kw.value):
                                    out.add(f"startup:{_dotted(kw.value)}")
                    for node in ast.walk(fn):
                        if isinstance(node, ast.Call) and _dotted(node.func) == "tmp_hygiene.reap_stale":
                            out.add("startup:tmp_hygiene.reap_stale")
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _call_name(node) == "submit_background" and node.args:
                name = _dotted(node.args[0])
                if name:
                    out.add(f"handoff:{mod}->{name}")
    # cron entries: GitHub workflow schedules and crontab-style files.
    wf = os.path.join(root, ".github", "workflows")
    if os.path.isdir(wf):
        for f in sorted(os.listdir(wf)):
            for m in re.finditer(r"^\s*-?\s*cron:\s*['\"]?([^'\"\n]+?)['\"]?\s*$", _read(root, os.path.join(".github", "workflows", f)), re.M):
                out.add(f"cron:{f}:{m.group(1)}")
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "__pycache__"]
        for f in filenames:
            if f == "crontab" or f.endswith(".cron"):
                out.add(f"cron:{os.path.relpath(os.path.join(dirpath, f), root)}")
    return out


def scan_env_knobs(root: str) -> set[str]:
    names: set[str] = set()
    files = _code_files(root)
    for rel in files:
        names.update(_FLEET_RE.findall(_read(root, rel)))
    return names


def scan_agent_types(root: str) -> set[str]:
    d = os.path.join(root, ".claude", "agents")
    if not os.path.isdir(d):
        return set()
    return {f[:-3] for f in os.listdir(d) if f.endswith(".md")}


def scan_fault_severities(root: str) -> set[str]:
    """The fleet fault severities (ADR-0021): `SEVERITIES` in consumer/capability_gap.py."""
    tree = _parse(root, os.path.join("consumer", "capability_gap.py"))
    if tree is None:
        return set()
    return {v for name, value in _module_assigns(tree) if name == "SEVERITIES" for v in _str_consts(value)}


def scan_check_primitives(root: str) -> set[str]:
    tree = _parse(root, os.path.join("consumer", "checks.py"))
    out: set[str] = set()
    if tree is None:
        return out
    for name, value in _module_assigns(tree):
        if name == "CHECKS" and isinstance(value, ast.Dict):
            out.update(k.value for k in value.keys if isinstance(k, ast.Constant) and isinstance(k.value, str))
    return out


def scan(root: str = REPO_ROOT) -> dict:
    """Everything the code expresses, as {section: set-or-dict-of-sets}."""
    result: dict = {}
    result.update(scan_labels(root))
    result.update(scan_markers(root))
    result["verdict_tokens"] = scan_verdict_tokens(root)
    result["agent_types"] = scan_agent_types(root)
    result["event_handlers"] = scan_event_handlers(root)
    result["triggers"] = scan_triggers(root)
    result["env_knobs"] = scan_env_knobs(root)
    result["check_primitives"] = scan_check_primitives(root)
    result["fault_severities"] = scan_fault_severities(root)
    return result


# ---------------------------------------------------------------- manifest I/O (a YAML subset)

HEADER = (
    "# fleet-bounds.yml -- the single source of what may exist (ADR-0020).\n"
    "# Every member of every vocabulary the fleet's code can express. consumer/test_bounds.py fails on\n"
    "# any code item missing here and on any entry here no longer in the code.\n"
    "# GROWING this file needs a bounds-change PR with owner sign-off (CODEOWNERS); shrinking is free.\n"
    "# Regenerate from the code with: python3 -m consumer.bounds --write\n"
)


def dump_manifest(data: dict) -> str:
    lines = [HEADER]
    for key in LIST_SECTIONS:
        lines.append(f"{key}:")
        lines.extend(f"  - {json.dumps(v)}" for v in sorted(data.get(key, ())))
        if not data.get(key):
            lines[-1] = f"{key}: []"
    lines.append("verdict_tokens:")
    for agent in sorted(data.get("verdict_tokens", {})):
        lines.append(f"  {agent}:")
        lines.extend(f"    - {json.dumps(v)}" for v in sorted(data["verdict_tokens"][agent]))
    for key in NUMERIC_SECTIONS:
        lines.append(f"{key}: {int(data[key])}")
    return "\n".join(lines) + "\n"


def parse_manifest(text: str) -> dict:
    """Parses exactly the subset dump_manifest() writes (no PyYAML dependency in CI)."""
    out: dict = {}
    key: str | None = None
    sub: str | None = None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        line = raw.strip()
        if indent == 0:
            name, _, rest = line.partition(":")
            rest = rest.strip()
            key, sub = name, None
            if rest == "[]":
                out[key] = {} if key in DICT_SECTIONS else []
            elif rest:
                out[key] = int(rest)
            else:
                out[key] = {} if key in DICT_SECTIONS else []
        elif line.startswith("- "):
            item = json.loads(line[2:])
            if key in DICT_SECTIONS:
                out[key][sub].append(item)
            else:
                out[key].append(item)
        elif key in DICT_SECTIONS and line.endswith(":"):
            sub = line[:-1]
            out[key][sub] = []
        else:
            raise ValueError(f"unparseable manifest line: {raw!r}")
    return out


def load_manifest(root: str = REPO_ROOT) -> dict:
    with open(os.path.join(root, MANIFEST_NAME), encoding="utf-8") as fh:
        return parse_manifest(fh.read())


def snapshot(root: str = REPO_ROOT, numeric: dict | None = None) -> dict:
    data = {k: sorted(v) if not isinstance(v, dict) else {a: sorted(t) for a, t in v.items()}
            for k, v in scan(root).items()}
    data.update(numeric or DEFAULT_NUMERIC)
    return data


# ---------------------------------------------------------------- runtime enforcement

_REFUSED: set[tuple[str, str]] = set()


def is_allowed(section: str, value: str, manifest: dict | None = None) -> bool:
    """True if `value` is a member of manifest[section]. Labels ending in ':' in the manifest
    are prefixes. Fails closed when the manifest cannot be read."""
    try:
        manifest = load_manifest() if manifest is None else manifest
    except (OSError, ValueError):
        return False
    for member in manifest.get(section, []):
        if value == member or (member.endswith(":") and value.startswith(member)):
            return True
    return False


def enforce(section: str, value: str, setter: str, repo: str | None = None, number: int | None = None) -> bool:
    """Runtime gate for the state-writing paths. Returns True if `value` may be written.
    Otherwise logs an error and files one deduplicated fleet fault issue in biffo-fleet (via
    capability_gap.file_capability_gap); repeat refusals of the same item file nothing more
    in this process, and the helper dedupes across processes by exact title."""
    if is_allowed(section, value):
        return True
    where = f"{repo}#{number}" if repo else "unknown"
    print(f"bounds: REFUSED {setter}({value!r}) at {where}: not in {MANIFEST_NAME} {section} -- {ADVICE}", flush=True)
    key = (section, value)
    if key not in _REFUSED:
        _REFUSED.add(key)
        try:
            from consumer.capability_gap import file_capability_gap

            title = f"FLEET FAULT (Standard): {value!r} is not in fleet-bounds.yml {section}"
            body = (f"Blocker class: FLEET FAULT\n\n`{setter}` was asked to write {value!r} "
                    f"({section}), which is not in `{MANIFEST_NAME}`, so the write was refused.\n\n"
                    f"Live instance: {where}\n\nTo resolve: {ADVICE}.")
            file_capability_gap(title, body, instance=where, marker=f"<!-- bounds-refusal:{section}:{value} -->")
        except Exception as e:  # noqa: BLE001
            print(f"bounds: could not file the fleet fault: {e}", flush=True)
    return False


# ---------------------------------------------------------------- comparison

def _flatten(section: str, value) -> set[str]:
    if isinstance(value, dict):
        return {f"{a}:{t}" for a, toks in value.items() for t in toks}
    return set(value)


def problems(root: str = REPO_ROOT, manifest: dict | None = None) -> list[str]:
    """One message per offending item: code not in the manifest, manifest not in the code."""
    manifest = load_manifest(root) if manifest is None else manifest
    found = scan(root)
    out: list[str] = []
    for section in LIST_SECTIONS + DICT_SECTIONS:
        code = _flatten(section, found.get(section, set()))
        listed = _flatten(section, manifest.get(section, []))
        for item in sorted(code - listed):
            out.append(f"{section}: {item!r} is in the code but not in {MANIFEST_NAME} -- {ADVICE}")
        for item in sorted(listed - code):
            out.append(f"{section}: {item!r} is in {MANIFEST_NAME} but no longer in the code (stale entry) -- "
                       f"remove it from {MANIFEST_NAME}")
    for section in NUMERIC_SECTIONS:
        if not isinstance(manifest.get(section), int) or isinstance(manifest.get(section), bool):
            out.append(f"{section}: missing or not an integer in {MANIFEST_NAME}")
    for section in set(manifest) - set(LIST_SECTIONS) - set(DICT_SECTIONS) - set(NUMERIC_SECTIONS):
        out.append(f"{section}: unknown section in {MANIFEST_NAME} -- {ADVICE}")
    return out


def main(argv: list[str]) -> int:
    if "--write" in argv:
        existing = {}
        try:
            existing = {k: v for k, v in load_manifest().items() if k in NUMERIC_SECTIONS}
        except OSError:
            pass
        with open(os.path.join(REPO_ROOT, MANIFEST_NAME), "w", encoding="utf-8") as fh:
            fh.write(dump_manifest(snapshot(numeric=existing or None)))
        return 0
    found = problems()
    for p in found:
        print(p)
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
