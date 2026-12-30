"""The one "could not read" result, and the tries a read gets before it is returned.

A reader that cannot read returns COULD_NOT_READ: never "absent" and never "no". It has no truth value, so a
caller that tests it like an empty or false answer raises instead of acting on one. A failed read is tried
TRIES times with a short backoff, and each failed try is logged with the reader, the item, gh's exit code and the
first line of its error, with anything that could be a token removed.

A GitHub rate limit is not a failed read: it says nothing about the item, and every try until its reset fails the
same way. Its first try sets the fleet-wide pause and cuts the work short (usage_limit.defer_for_github() raises
pool.UsageLimited); while the pause holds no read is tried at all.

A bare GET (`gh api [--paginate] <path>`) passed through conditional_get() is sent with the ETag of its last answer, so
a re-read of an unchanged issue or comment list is answered 304, which costs no rate limit.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

TRIES = 3
BACKOFF_SECONDS = 0.5  # times the number of tries already failed
sleep = time.sleep  # tests replace it
_MAX_ERROR = 300

_TOKENS = (
    # GitHub tokens: ghp_, gho_, ghu_, ghs_, ghr_. An installation token may be ghs_<appid>_<JWT>, so `.` and `-`
    # are part of it; a final `.` is not (it ends a sentence).
    re.compile(r"\bgh[a-z]_[A-Za-z0-9_.-]*[A-Za-z0-9_-]"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]+"),
    re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+"),  # a JWT
    re.compile(r"(?<=://)[^/\s@]+(?=@)"),  # credentials in a URL
)
# Whatever follows a word that introduces a credential; group 1 is kept.
_AFTER_KEYWORD = re.compile(r"(?i)\b((?:bearer|token|authorization)[\"']?\s*[:= ]\s*[\"']?)[A-Za-z0-9._~+/=-]{16,}")


class CouldNotRead:
    """The result of a read that failed. One instance, COULD_NOT_READ, compared with `is`."""

    def __bool__(self) -> bool:
        raise TypeError("COULD_NOT_READ is neither absent nor no: test `is COULD_NOT_READ` first")

    def __repr__(self) -> str:
        return "COULD_NOT_READ"


COULD_NOT_READ = CouldNotRead()


def log(msg: str) -> None:
    print(msg, flush=True)


def error_line(text) -> str:
    """The first non-empty line of an error, without tokens."""
    line = next((x.strip() for x in str(text or "").splitlines() if x.strip()), "(no error output)")
    for pattern in _TOKENS:
        line = pattern.sub("[redacted]", line)
    return _AFTER_KEYWORD.sub(r"\1[redacted]", line)[:_MAX_ERROR]


def read(
    reader: str,
    item: str,
    run: Callable[[], subprocess.CompletedProcess | None],
    parse: Callable[[subprocess.CompletedProcess], object],
    not_run: Callable[[], str] = lambda: "",
):
    """parse(run()) of the first of TRIES tries that answers, else COULD_NOT_READ. `run` returns None when gh could
    not be run at all (`not_run()` says why); `parse` returns COULD_NOT_READ when the result holds no answer.
    `reader` and `item` name the read in the log. Raises pool.UsageLimited for a GitHub rate limit."""
    from consumer import usage_limit  # lazy: usage_limit's imports come back here

    for tried in range(TRIES):
        usage_limit.defer_for_github()
        if tried:
            sleep(BACKOFF_SECONDS * tried)
        code, error = "none", ""
        try:
            result = run()
            if result is None:
                error = not_run() or "gh could not be run"
            else:
                value = parse(result)
                if value is not COULD_NOT_READ:
                    return value
                code = result.returncode
                error = result.stderr or ("its output could not be parsed" if code == 0 else "")
        except (OSError, subprocess.SubprocessError) as e:
            error = f"{type(e).__name__}: {e}"
        log(
            f"could not read: reader={reader} item={item} gh_exit={code} error={error_line(error)} "
            f"(try {tried + 1} of {TRIES})"
        )
        if code != "none":
            usage_limit.defer_for_github(error)
    return COULD_NOT_READ


# ------------------------------------------------------------------ conditional GETs

# The last 200 answer of each bare GET, by its argv: (ETag, body). GitHub decides a 304 against the resource as it is
# now, so a stored body is only ever given back when it is still the current one: a comment, label or body written by
# the fleet, an agent or a person changes the ETag, and the next read is a full one. There is nothing to invalidate.
ETAG_LIMIT = 1024  # answers kept, least recently used dropped first
ETAG_BYTES = 64 * 2**20  # and no more than this much body text in all
_etags: OrderedDict[tuple, tuple[str, str]] = OrderedDict()
_etag_lock = threading.Lock()
# One `--include` header block: the status line, the headers, a blank line (or the end: a 304 has no body). GitHub's
# JSON body holds no raw newline, so no body line can start a block.
_HEAD = re.compile(r"(?:^|(?<=\n))HTTP/[\d.]+ (\d{3})[^\n]*\n(.*?)(?:\r?\n\r?\n|\r?\n?\Z)", re.S)
_DEFAULT_PER_PAGE = 30


def _bare_get(args: list[str]) -> str | None:
    """The path of `gh api [--paginate] <path>` with nothing else (no method, field, header or --jq); else None."""
    rest = [a for a in args[2:] if a != "--paginate"]
    return rest[0] if args[:2] == ["gh", "api"] and len(rest) == 1 and not rest[0].startswith("-") else None


def _whole(path: str, body: str) -> bool:
    """Whether an unchanged first page is the whole answer: an object, or a list shorter than its page. A full page
    is not stored: a comment added after it goes on a second page, and the first page's ETag does not change."""
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, list):
        return isinstance(data, dict)
    m = re.search(r"[?&]per_page=(\d+)", path)
    return len(data) < (int(m.group(1)) if m else _DEFAULT_PER_PAGE)


def conditional_get(run: Callable, args: list[str], env: dict | None = None):
    """run(args, env), for a bare GET sent with `--include` and the ETag of its last answer: a 304 (unchanged, no rate
    limit) gives back the stored body with exit 0. Any other call is run as it is. stdout never holds the headers."""
    path = _bare_get(args)
    if path is None:
        return run(args, env)
    key = tuple(args)
    with _etag_lock:
        seen = _etags.get(key)
    result = run([*args, "--include", *(["-H", f"If-None-Match: {seen[0]}"] if seen else [])], env)
    out = result.stdout if isinstance(getattr(result, "stdout", None), str) else ""
    heads = _HEAD.findall(out)
    if not heads:
        return result
    status, head = heads[0]
    if status == "304" and seen:
        with _etag_lock:
            if key in _etags:
                _etags.move_to_end(key)
        return subprocess.CompletedProcess(args, 0, seen[1], "")
    body = _HEAD.sub("", out)
    etag = re.search(r"(?im)^etag:[ \t]*(\S[^\r\n]*?)[ \t]*\r?$", head)
    if (result.returncode == 0 and status == "200" and len(heads) == 1 and etag and 'rel="next"' not in head
            and len(body) <= ETAG_BYTES // 16 and _whole(path, body)):
        with _etag_lock:
            _etags[key] = (etag.group(1), body)
            _etags.move_to_end(key)
            size = sum(len(b) for _, b in _etags.values())
            while len(_etags) > ETAG_LIMIT or size > ETAG_BYTES:
                size -= len(_etags.popitem(last=False)[1][1])
    return subprocess.CompletedProcess(args, result.returncode, body, result.stderr)


def json_rows(text) -> list | CouldNotRead:
    """The items of a JSON answer: every page of a `--paginate` list, or one object a line (`--jq '.[]'`), in order.
    COULD_NOT_READ when it is not JSON."""
    decoder, rows, i, text = json.JSONDecoder(), [], 0, text or ""
    while True:
        while i < len(text) and text[i] in " \t\r\n":
            i += 1
        if i == len(text):
            return rows
        try:
            value, i = decoder.raw_decode(text, i)
        except json.JSONDecodeError:
            return COULD_NOT_READ
        rows.extend(value if isinstance(value, list) else [value])
