"""The out-of-scope blocker block: how an agent reports work outside the repo it was given.

The builder, implementer and rebaser may end their message with this block.

* From the builder or rebaser, and from the implementer on ordinary issue work, it is not parsed or filed: the
  fleet files no work because something failed (an unexpected failure stops and is shown, and a
  person clears it). The agent's message, block included, is the detail of the item's `needs-human` comment, so the
  person who clears it reads the blocker there. Filing it as an issue the item waited on turned one CI break into
  ten duplicate blocker issues and a wait chain that held twelve PRs.
* From the implementer on gaps the closer re-queued (ELSEWHERE_BRIEF), a block naming another repo the fleet runs
  IS filed there (cross_repo.file_elsewhere) and the issue waits on it: that is product work the verified Done-when
  asks for, not a failure. An implementer can find its gaps
  live in other repos and need a way to say so. A block there naming the issue's OWN
  repo (in full, never `this`) is a follow-up issue filed in that repo (cross_repo.file_followups): an implementer
  asked for numbered follow-up issues cannot create them itself.
"""
from __future__ import annotations

from consumer import config

_TEMPLATE = config.get().template_repo  # [repos] template
_UPSTREAM = f", or `upstream` for {_TEMPLATE}" if _TEMPLATE else ""

OOS_BRIEF = (
    "\n\nIf you find a real break that is NOT caused by this work and is out of its scope "
    "(e.g. a repo-wide failure affecting every PR), say so: end your message with exactly this block, "
    "so the person who clears the item sees it:\n\n"
    "### Out-of-scope blocker\n"
    "<a short, specific title>\n"
    f"Repo: <owner/repo it belongs in, or `this` for this repo{_UPSTREAM}>\n"
    "Check: <the failing check name, if any>\n"
    "Evidence: <what you observed>\n"
    "Proposed fix: <what should change>\n\n"
    "The evidence must be what you observed in this run: re-run the failing check now, never copy an earlier "
    "comment's diagnosis."
)

# Added to the implementer's brief only when the closer re-queued the issue with a gap list.
ELSEWHERE_BRIEF = (
    "\n\nIf a closure gap's fix lies in ANOTHER repo, not this one, end your message with one "
    "`### Out-of-scope blocker` block (the format above) per target repo, with `Repo: <owner/repo>` naming a repo "
    "you actually checked, and return COULD_NOT_COMPLETE. The fleet files that work in the named repo and this issue "
    "waits on it. If a gap asks for follow-up issues in THIS repo, add one such block per follow-up with `Repo:` set to "
    "this repo's full owner/repo (never `this`): the fleet files each here. Return DONE if the rest of the work is "
    "done (the follow-ups are filed alongside your PR), otherwise COULD_NOT_COMPLETE and this issue waits on them."
)

# Added to every implementer brief: the counterpart of the closer's out-of-scope blocker for work that must wait.
BLOCKED_BY_BRIEF = (
    "\n\nIf an owner comment, or the item's plan, puts another OPEN item ahead of this one, do not implement and do "
    "not park it: re-check that the item is still open, then end your message with this block and return "
    "COULD_NOT_COMPLETE. The fleet records a wait on the named item and runs this one again when it closes:\n\n"
    "### Blocked by\n"
    "Condition: item(<owner/repo#N>)\n\n"
    "`event(check_suite, <sha>)`, `check(<primitive>, <args>)` and `gap: <title>` (a capability the fleet lacks) "
    "are the other conditions the block takes."
)
