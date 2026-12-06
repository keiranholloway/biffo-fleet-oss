"""The one "could not read" result, and the tries a read gets before it is returned.

A reader that cannot read returns COULD_NOT_READ: never "absent" and never "no". It has no truth value, so a
caller that tests it like an empty or false answer raises instead of acting on one. A failed read is tried
TRIES times with a short backoff, and each failed try is logged with the reader, the item, gh's exit code and the
first line of its error, with anything that could be a token removed.
"""

from __future__ import annotations

import re
import subprocess
import time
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
    `reader` and `item` name the read in the log."""
    for tried in range(TRIES):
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
    return COULD_NOT_READ
