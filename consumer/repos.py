"""The single source of truth for which repos this pipeline is allowed to act on: the operator's
config (`repos.enabled`, a list, or `repos.enabled_file`, a plain-text file of one owner/repo per
line with `#` comments; see consumer/config.py). With neither set, the bundled enabled-repos.txt
beside this package is read.

This is deliberately NOT "a webhook happens to exist pointing at our queue" -- nothing in
this repo can see or audit GitHub's own webhook config, and several repos could share one
queue by accident or malice. poll.py checks every incoming event's repo against this list
and refuses to dispatch anything for a repo not listed here, regardless of what SQS
delivers or what a `synchronize`/`opened` payload claims.
"""
from __future__ import annotations

from pathlib import Path

from consumer import config

DEFAULT_PATH = config.BUNDLED_ENABLED_REPOS


def load_enabled_repos(path: Path | None = None) -> frozenset[str]:
    """Re-read fresh on every call, not cached -- the list is tiny, and a long-running
    consumer process picking up an edit without a restart matters more than the cost of
    re-reading it. An explicit `path` reads that plain-text file. A missing file means
    nothing is enabled, never "everything is".
    """
    if path is not None:
        return config.parse_repo_file(Path(path))
    return config.get().enabled_repo_list()
