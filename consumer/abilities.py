"""What an agent could not do, said so the fleet can route it: the one vocabulary of missing abilities.

The closer, the verifier and the prosecutor may end their output with

    ### Missing capability
    <ability>: <what it would have observed>

`<ability>` is a member of ABILITIES. A missing ability that no agent in the lane holds is a gap in the fleet,
and the item goes to `needs-human` with the missing ability as its cause (escalate.fail_on_fault): granting it is
a person's call. An ability an agent of the lane does hold is not a gap: the closer has no browser and cannot write
on dev, but the live verifier can, so the closer's item goes to the verifier. A name outside the vocabulary goes
to `needs-human` too. The vocabulary is finite and grows only with an ability today's items
show the fleet lacks (for example CloudTrail and terraform apply, or a rendered page).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

SECTION = "### Missing capability"


@dataclass(frozen=True)
class Ability:
    name: str
    what: str  # what having it lets an agent do, completing "an agent can ..."
    holders: frozenset  # the agents that have it today


ABILITIES: dict[str, Ability] = {a.name: a for a in (
    Ability("browser", "render and drive a live page in a browser", frozenset({"verifier"})),
    Ability("dev-write", "create, change and delete data on dev as a test persona", frozenset({"verifier"})),
    Ability("aws-read", "read AWS beyond CloudWatch Logs and Metrics (CloudTrail, EC2, IAM, ...)", frozenset({"verifier"})),
    Ability("infra-apply", "apply an infrastructure change and observe the result (terraform apply)", frozenset()),
    Ability("cross-account-read", "read another AWS account, or a repo its GitHub token does not reach", frozenset()),
)}


@dataclass(frozen=True)
class Missing:
    name: str      # as the agent wrote it, normalised; not necessarily in ABILITIES
    observe: str   # what it would have observed with it
    line: str      # the line as written

    @property
    def ability(self) -> Ability | None:
        return ABILITIES.get(self.name)


_HEADING = re.compile(r"^#{2,3}\s+Missing capability\s*$", re.IGNORECASE)
_ANY_HEADING = re.compile(r"^#{1,6}\s+\S")


def parse_missing(text: str | None) -> Missing | None:
    """The last `### Missing capability` section's one `<ability>: <observation>` line; None when there is none
    or the line has no `:`. Never raises."""
    lines = (text or "").splitlines()
    starts = [i for i, line in enumerate(lines) if _HEADING.match(line.strip())]
    if not starts:
        return None
    for line in lines[starts[-1] + 1:]:
        s = line.strip()
        if not s:
            continue
        if _ANY_HEADING.match(s) or s.startswith("VERDICT:"):
            return None
        s = s.lstrip("-* ").strip()
        name, sep, observe = s.partition(":")
        name = name.strip().strip("`*").strip().lower().replace("_", "-").replace(" ", "-")
        if not sep or not name:
            return None
        return Missing(name, observe.strip(), s)
    return None


def gap_ability(missing: Missing | None, lane: tuple[str, ...]) -> Ability | None:
    """The vocabulary's ability when `missing` names one that no agent of `lane` holds (a fleet gap), else None:
    nothing named, a name outside the vocabulary (the item goes to `needs-human`), or an ability the lane has."""
    ability = missing.ability if missing is not None else None
    if ability is None or ability.holders & set(lane):
        return None
    return ability


def held_by(missing: Missing | None, agent: str) -> bool:
    """True when `missing` names an ability `agent` has (the closer's item goes to that agent)."""
    ability = missing.ability if missing is not None else None
    return ability is not None and agent in ability.holders


def fault(ability: Ability, missing: Missing, agent: str, detail: str):
    """The escalate.Fault for a missing ability: its identity is the ability, whatever agent or item hit it."""
    from consumer.escalate import FAULT_MISSING_ABILITY, Fault

    shown = (f"The {agent} could not finish because it cannot {ability.what}.\n"
             f"It would have observed: {missing.observe or '(not said)'}\n\n{detail.strip()}")
    return Fault(FAULT_MISSING_ABILITY, shown, ability.name,
                 f"An agent of the fleet can {ability.what}, and consumer/abilities.py lists it as a holder of "
                 f"`{ability.name}`")


def brief_section(agent: str, also: dict[str, str] | None = None) -> str:
    """The output contract for `agent`'s brief: the section and the vocabulary. `also` maps another agent of the
    lane to what it does with an ability it holds (the closer's item goes to the verifier)."""
    lines = []
    for a in ABILITIES.values():
        held = " (you have this: it is not missing)" if agent in a.holders else "".join(
            f" ({other} has this: {what})" for other, what in (also or {}).items() if other in a.holders)
        lines.append(f"- `{a.name}`: {a.what}{held}")
    return (
        "\n\nIf an ability you do not have stopped you from observing something, end your message (before the "
        f"verdict line) with:\n\n{SECTION}\n<ability>: <what you would have observed with it>\n\n"
        "one line, naming exactly one of these abilities:\n" + "\n".join(lines) + "\n\n"
        "Name an ability only after a real attempt failed for lack of it. Anything else you could not do: "
        "leave the section out and say what failed."
    )
