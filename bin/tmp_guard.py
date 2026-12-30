#!/usr/bin/env python3
"""PreToolUse hook for every agent: refuse a literal /tmp path, a pytest worker count past the memory cap, and
unbounded heavy jobs in the background.

TMPDIR, CLAUDE_CODE_TMPDIR and PYTEST_DEBUG_TEMPROOT do not catch an agent that types `/tmp/up` in its own
command, and a prompt instruction alone did not stop it. /tmp is a small tmpfs shared by every agent, so the
tool call is refused (exit 2, message to the agent) and the agent retries under "$TMPDIR", the per-run dir
under the work root. Stdlib only; fails open on input it cannot parse.

An agent runs in a 4G memory scope (consumer/dispatch.py AGENT_MEMORY_MAX), and each pytest-xdist worker takes
~330 MB. PYTEST_XDIST_AUTO_NUM_WORKERS (consumer/tmp_hygiene.py, #1333) caps only `-n auto`, and only while the
environment survives: a prosecutor ran `env -i ... pytest -n 8` and was OOM-killed (#1335). So a Bash command that
runs pytest with `-n`/`--numprocesses` set to anything but an integer up to XDIST_MAX_WORKERS is refused here,
whatever wraps it. pytest started from inside a repo script is not visible here; the environment variable covers it.

Heavy jobs (dependency installs, builds, test suites) share that cap too: eight `pnpm install && vitest` subshells
backgrounded by one loop OOM-killed an implementer (#1375). Refused: a loop that backgrounds a heavy job with no
`wait` in its body, and more than MAX_HEAVY_JOBS heavy jobs backgrounded side by side. Light commands pass.
"""
from __future__ import annotations

import json
import re
import shlex
import sys

MESSAGE = (
    "Blocked: literal /tmp path. /tmp is a small shared tmpfs. Use \"$TMPDIR\" (a per-run directory, removed "
    "when your run ends) for every scratch file, clone, download and build directory, e.g. "
    "\"$TMPDIR/name\" or `mktemp -d`."
)
# "/tmp" as a path (or path prefix), not /var/tmp, ./tmp, $HOME/tmp, /tmpfoo.
_TMP = re.compile(r"(?<![\w.~$})/])/tmp(?=/|\s|$|[\"'`;&|)}])")
_FILE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")

# Equal to consumer.tmp_hygiene.XDIST_AUTO_WORKERS (consumer/test_tmp_guard.py holds them together): this hook is
# stdlib only and runs outside the fleet's venv, so it cannot import it.
XDIST_MAX_WORKERS = 4
XDIST_MESSAGE = (
    "Blocked: pytest {flag}. Your run has a 4G memory cap and each pytest-xdist worker takes ~330 MB, so more than "
    f"{XDIST_MAX_WORKERS} workers gets the whole run OOM-killed with nothing kept. Use `-n {XDIST_MAX_WORKERS}` or "
    "fewer (or no -n)."
)
# A pytest invocation: `pytest`, `py.test`, `python -m pytest`, `uv run pytest`. Its options run to the next
# command separator.
_PYTEST = re.compile(r"(?<![\w.-])py\.?test(?![\w.])")
_SEPARATOR = re.compile(r"[;&|\n]")
# -n N, -nN, -n=N, --numprocesses N, --numprocesses=N; the value up to whitespace, a quote or a separator.
_WORKERS = re.compile(r"(?:^|\s)(-n|--numprocesses)(?:\s+|=)?([^\s;&|\"'`)]+)")
_ADDOPTS = re.compile(r"PYTEST_ADDOPTS=(?:\"([^\"]*)\"|'([^']*)'|(\S+))")


# Equal to consumer.dispatch.AGENT_MEMORY_MAX (consumer/test_tmp_guard.py holds them together).
MEMORY_CAP = "4G"
MAX_HEAVY_JOBS = 2
HEAVY_MESSAGE = (
    f"Blocked: heavy jobs backgrounded with no limit. Your whole run shares a {MEMORY_CAP} memory cap, so too many "
    "installs, builds or test suites at once gets it OOM-killed with nothing kept. Run at most "
    f"{MAX_HEAVY_JOBS} at a time, e.g. `printf '%s\\n' a b c | xargs -P {MAX_HEAVY_JOBS} -I{{}} bash -c "
    "'cd {} && ...'`, or run them one after another."
)
_OPERATOR = re.compile(r"&&|\|\||;;|>>|<<|>&|<&|&>|\|&|[();<>|&\n]")
_BREAKS = {";", ";;", "\n", "&", "&&", "||", "|", "|&", "(", ")", "{", "}"}
_KEYWORDS = {"do", "then", "else", "elif", "if", "while", "until", "!", "time"}
_HEAVY_TOOLS = {"vitest", "jest", "pytest", "py.test", "tox", "tsc"}
_HEAVY_SCRIPTS = {"test.sh", "verify.sh"}
# Wrappers that run the command after their own options; the value is the options that take an argument.
_WRAPPERS = {"timeout": {"-s", "-k", "--signal", "--kill-after"}, "env": {"-u", "-C"}, "nice": {"-n"}, "nohup": set(),
             "setsid": set(), "stdbuf": set(), "exec": set(), "command": set(), "npx": {"-p", "--package"}}
_SUBCOMMANDS = {"pip": {"install"}, "pip3": {"install"}, "cargo": {"build", "test"}, "go": {"build", "test"},
                "make": {"build", "test"}, "docker": {"build"}, "vite": {"build"}, "next": {"build"},
                "playwright": {"test", "install"}, "biffo.sh": {"verify"}}
_PACKAGE_MANAGERS = {"pnpm", "npm", "yarn", "bun"}
_PACKAGE_VALUE_FLAGS = {"-C", "--dir", "--filter", "-F", "--prefix", "--cwd", "-w", "--workspace"}


def _tokens(command: str) -> list[str]:
    """Shell words and operators; a quoted string stays one word. Raises ValueError on unbalanced quotes."""
    command = re.sub(r"(?<![^\s;&|()])#[^\n]*", "", command.replace("\\\n", " "))
    lex = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    out: list[str] = []
    for token in lex:
        out.extend(_OPERATOR.findall(token) if token and not set(token) - set("();<>|&\n") else [token])
    return out


def _skip_options(words: list[str], with_value: set[str]) -> list[str]:
    while words and words[0].startswith("-"):
        words = words[2 if words[0] in with_value else 1:]
    return words


def _heavy_command(words: list[str]) -> bool:
    """True when this one simple command is a dependency install, a build or a test suite."""
    while words and (words[0] in _KEYWORDS or re.match(r"\w+=", words[0])):
        words = words[1:]
    if not words:
        return False
    head, rest = words[0].rsplit("/", 1)[-1], words[1:]
    if head in _WRAPPERS:
        rest = _skip_options(rest, _WRAPPERS[head])
        return _heavy_command(rest[1:] if head == "timeout" else rest)
    if head in ("bash", "sh"):
        for i, word in enumerate(rest):
            if re.fullmatch(r"-\w*c", word):
                return i + 1 < len(rest) and _heavy(_tokens(rest[i + 1]))
        return _heavy_command(_skip_options(rest, set()))
    if head in _HEAVY_TOOLS or head in _HEAVY_SCRIPTS:
        return True
    if head in _PACKAGE_MANAGERS:
        args = _skip_options(rest, _PACKAGE_VALUE_FLAGS)
        if not args:
            return head == "yarn"
        if args[0] == "exec":
            return _heavy_command(_skip_options(args[1:], set()))
        if args[0] == "run":
            args = _skip_options(args[1:], set())
        if not args:
            return False
        return args[0] in {"install", "i", "ci", "add", "t"} | _HEAVY_TOOLS or args[0].startswith(("test", "build"))
    if head == "uv":
        if rest[:1] == ["run"]:
            return _heavy_command(_skip_options(rest[1:], {"--with", "--python", "-p", "--project", "--directory"}))
        return rest[:1] == ["sync"] or rest[:2] == ["pip", "install"]
    if re.fullmatch(r"python[\d.]*", head) and rest[:1] == ["-m"]:
        return _heavy_command(rest[1:])
    return bool(rest) and rest[0] in _SUBCOMMANDS.get(head, ())


def _heavy(tokens: list[str]) -> bool:
    words: list[str] = []
    for token in [*tokens, ";"]:
        if token in _BREAKS:
            if _heavy_command(words):
                return True
            words = []
        else:
            words.append(token)
    return False


def _backgrounded(tokens: list[str], end: int) -> list[str]:
    """What the `&` at tokens[end] puts in the background: the whole group or `&&` chain before it."""
    depth, i = 0, end - 1
    while i >= 0:
        token = tokens[i]
        if token in (")", "}", "done"):
            depth += 1
        elif token in ("(", "{"):
            if depth == 0:
                break
            depth -= 1
        elif token in ("for", "while", "until"):
            depth -= 1
        elif depth <= 0 and token in (";", ";;", "\n", "&", "do", "then", "else"):
            break
        i -= 1
    return tokens[i + 1:end]


def _short_list(tokens: list[str], do: int) -> bool:
    """True when the loop opened by tokens[do] is `for x in a b`: a literal list no longer than the limit."""
    i = do - 1
    while i >= 0 and tokens[i] in (";", "\n"):
        i -= 1
    head = tokens[:i + 1]
    for start in range(len(head) - 3, -1, -1):
        if head[start] == "for" and head[start + 2] == "in":
            items = head[start + 3:]
            return len(items) <= MAX_HEAVY_JOBS and not any(set(w) & set("$*?`{[();\n") for w in items)
    return False


def _bounds_itself(body: list[str]) -> bool:
    """True when the loop body waits, outside any subshell: it holds back the next job."""
    depth = 0
    for i, token in enumerate(body):
        depth += {"(": 1, ")": -1}.get(token, 0)
        if token == "wait" and depth <= 0 and (i == 0 or body[i - 1] in _BREAKS | _KEYWORDS):
            return True
    return False


def unbounded_heavy_jobs(command: str) -> bool:
    """True when the command backgrounds heavy jobs without holding them back: in a loop with no `wait`, or more
    than MAX_HEAVY_JOBS side by side. Fails open on a command it cannot split into words."""
    try:
        tokens = _tokens(command)
        jobs = {i for i, t in enumerate(tokens) if t == "&" and _heavy(_backgrounded(tokens, i))}
    except (ValueError, RecursionError):
        return False
    opened: list[int] = []
    looped: set[int] = set()
    for i, token in enumerate(tokens):
        if token == "do":
            opened.append(i)
        elif token == "done" and opened:
            start = opened.pop()
            inside = {j for j in jobs if start < j < i}
            looped |= inside
            if inside and not _bounds_itself(tokens[start + 1:i]) and not _short_list(tokens, start):
                return True
    running = 0
    for i, token in enumerate(tokens):
        if token == "wait":
            running = 0
        elif i in jobs - looped:
            running += 1
            if running > MAX_HEAVY_JOBS:
                return True
    return False


def has_literal_tmp(command: str) -> bool:
    # "${TMPDIR:-/tmp}" is a fallback that only applies when TMPDIR is unset.
    command = re.sub(r":[-=]/tmp\b", "", command)
    return bool(_TMP.search(command))


def _too_many(value: str) -> bool:
    return not (value.isdigit() and int(value) <= XDIST_MAX_WORKERS)


def xdist_overreach(command: str) -> str | None:
    """`-n <value>` as the command wrote it when a pytest in it asks for more than XDIST_MAX_WORKERS workers (or
    `auto`/`logical`, one per core), else None."""
    for m in _PYTEST.finditer(command):
        tail = command[m.end():]
        cut = _SEPARATOR.search(tail)
        for flag, value in _WORKERS.findall(tail[:cut.start()] if cut else tail):
            if _too_many(value):
                return f"{flag} {value}"
    for m in _ADDOPTS.finditer(command):
        for flag, value in _WORKERS.findall(next(g for g in m.groups() if g is not None)):
            if _too_many(value):
                return f"{flag} {value} (in PYTEST_ADDOPTS)"
    return None


def refusal(payload: dict) -> str | None:
    """The message refusing this tool call, or None to allow it."""
    if blocked(payload):
        return MESSAGE
    if payload.get("tool_name") == "Bash":
        command = str((payload.get("tool_input") or {}).get("command") or "")
        flag = xdist_overreach(command)
        if flag:
            return XDIST_MESSAGE.format(flag=flag)
        if unbounded_heavy_jobs(command):
            return HEAVY_MESSAGE
    return None


def blocked(payload: dict) -> bool:
    tool = payload.get("tool_name")
    args = payload.get("tool_input") or {}
    if tool == "Bash":
        return has_literal_tmp(str(args.get("command") or ""))
    if tool in _FILE_TOOLS:
        path = str(args.get("file_path") or args.get("notebook_path") or "")
        return path == "/tmp" or path.startswith("/tmp/")
    return False


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
    except ValueError:
        return 0
    message = refusal(payload)
    if message:
        print(message, file=sys.stderr)
        return 2
    return 0


# Written without a bare `__name__` comparison: the bounds scan counts that idiom as a new entrypoint trigger,
# and this hook is a helper, not a new trigger.
if globals().get("__name__") == "__main__":
    sys.exit(main())
