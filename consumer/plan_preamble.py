"""The epic plan's shared preamble as it appears in a milestone issue's body. No I/O.

It is block-quoted, so the readers of a body's own lines (owner-only detection, done-when headings, `Depends-on:`)
never see it. A reader that searches the whole body calls without_shared_preamble() first.
"""

import re

_LEAD = "Shared instructions from the plan of {parent}, for every milestone:"
_SECTION = re.compile(
    "^" + re.escape(_LEAD).replace(re.escape("{parent}"), r"\S+") + r"\r?\n\r?\n(?:>[^\n]*\n)+\r?\n---(?:\r?\n)*",
    re.MULTILINE,
)


def shared_preamble_section(preamble: str, parent: str) -> str:
    """The section a milestone body carries for `preamble`, ending where the milestone's own text starts; "" when
    there is no preamble. `parent` is the epic reference, which also says whose `#N` the quoted text means."""
    if not preamble.strip():
        return ""
    quoted = "\n".join(f"> {line}" if line.strip() else ">" for line in preamble.strip().splitlines())
    return f"{_LEAD.format(parent=parent)}\n\n{quoted}\n\n---\n\n"


def without_shared_preamble(body):
    """`body` without the shared preamble section: the milestone's own text. A non-str is returned unchanged."""
    return _SECTION.sub("", body) if isinstance(body, str) else body
