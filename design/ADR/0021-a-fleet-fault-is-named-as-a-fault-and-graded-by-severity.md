# ADR-0021: A fleet fault is named as a fault and graded by severity

**Status:** Proposed 2026-12-06. Accepted when the owner merges the pull request that adds it.
**Date:** 2026-12-06
**Deciders:** Keiran Holloway (owner)
**Amends:** [ADR-0020](0020-a-bounded-six-state-model-with-friction-on-growth.md). Where ADR-0020 and
its amendments say "capability failure", "capability gap" or "CAPABILITY issue", read "fleet fault".
It adds one bounded vocabulary, `fault_severities` (ADR-0020 §2).

## Context

ADR-0020 §3 says a capability failure is never a decision for the owner. When the fleet cannot take a
step itself, it files one fleet-gap issue and the stuck items wait on it. The fleet titles these
issues `CAPABILITY: …` and marks them `Blocker class: CAPABILITY`. It has filed 74 of them.

The owner reviewed this on 2026-12-06 and found the name misleading. "Capability" reads as something
new, a feature or an enhancement, but each of these issues says the opposite: the fleet itself is
broken and cannot finish a step. The name also gives no sense of how much it matters. A token that
cannot be minted stops all work on a repo; a bookkeeping slip strands one item. Both read the same.

Since #1255 (2026-12-06) the fleet no longer triages, plans or implements these issues, because it
twice closed one with an unrelated change and released the items waiting on it into the same
failure (#1247 by #1248, #1224 by #1240). So the owner reads every one of them, and needs to see at a
glance which to fix first.

## Decision

### 1. The name is "fleet fault"

A fleet fault is a step the fleet cannot complete however often it retries: a fault in the fleet
itself, not in the repository it works on. Its issue is titled

    FLEET FAULT (<severity>): <what is wrong>

and its body starts with the line `Blocker class: FLEET FAULT`. Docs, agent briefs and log lines say
"fleet fault" where they said "capability" or "capability gap". The single door that files them, and
deduplicates and serialises the filings, is unchanged.

Internal code identifiers (the `capability_gap` module and its functions) keep their names in this
change, to keep it mechanical. Renaming them is free to do later and changes no behaviour.

### 2. Every fleet fault has one of four severities

The owner's definitions:

| Severity | Meaning |
|---|---|
| **Critical** | Blocking. It needs fixing as soon as possible. |
| **High** | A problem that is probably introducing inefficiencies and slowing work down. |
| **Standard** | Affects more than one issue and is likely to come up again, but is not blocking or massively inefficient. Most issues sit at this level. |
| **Low** | Nice to have, not causing problems: an improvement, not critical. |

These four are a bounded vocabulary under ADR-0020 §2: they are listed in `fleet-bounds.yml` as
`fault_severities`, and adding one needs a bounds change with owner sign-off.

### 3. Each filing site states its severity

The fleet grades a fault by what it stops, at the place it is filed. There is no default, so a new
filing site has to choose.

| Fault | What it stops | Severity |
|---|---|---|
| The read-only GitHub App token could not be minted | All work on that repo | Critical |
| An environment fault (a missing tool, no disk headroom, and the like) | Every item that hits it | Critical |
| An agent run ends without a verdict twice | Paid agent runs are wasted and the item stalls | High |
| The fleet cannot read or write an item after its retries | Items wait until GitHub answers; everything slows | High |
| The fleet's own bookkeeping left an item with no next step | One item each time, and it recurs | Standard |
| An agent returns the same outcome twice on the same evidence, or names a gap itself | The item it happened on, and it recurs | Standard |
| A value is not in `fleet-bounds.yml` | That item, until the owner adds the bound | Standard |

The fleet never files a Low fault. Low is for improvements, which a person grades by hand.

### 4. The owner's grade stands

The fleet sets a fault's severity only when it files the issue. A repeat of the same fault is matched
on the text after the severity, so it lands on the existing issue as a comment, whatever severity
that issue now carries. The owner re-grades a fault by editing its title, and the fleet never changes
it back.

One exception: a "tests could not run" fault is one open issue per repo, titled
`FLEET FAULT (Standard): tests could not run in <owner/repo>`, because agents word the same cause
differently. A cause the issue does not yet record is added to it as a comment; a recorded one adds
nothing. An open fault whose title still ends with its cause counts as that repo's fault.

### 5. Severity informs, and changes no behaviour yet

Severity is for the owner to read. It does not change how items wait, retry or are released. Acting
on it (alerting the owner on a Critical fault, or ordering work by severity) belongs to the owner's
planned priority scheme for agent-filed work, which is expected to use the same four levels.

### 6. No legacy title is recognised

The fleet recognises only the new title and marker. The one open `CAPABILITY:` issue at the time of
this change (#1261) is retitled when it lands; closed ones are left as they are, because the fleet
deduplicates against open issues only.

### 7. A fleet fault is held for the owner (amendment, 2026-12-31, #1540)

A fault issue is never `ready`. It is **held**: it carries `needs-human`, and no agent is dispatched
for it by intake, an edit, a retry, an owner's comment, the startup re-route of `needs-human` items or
a wait clearing. The single filing door sets the state on every fault it files; fault issues still
open and `ready` are relabelled when the poller starts. The hold is read from the issue's title and
body, so it applies before any label is written, and an issue the fleet cannot read is treated as
held. A held fault carries no question and options: the liveness report lists it neither as unclaimed
nor as a stuck park, and items waiting on it are released when it closes. What approving a fault does
is unchanged.

## Consequences

- An owner reading the issue list sees what is broken and how badly, without opening each issue.
- The vocabulary grows by one bounded set of four, against the removal of one misleading word.
- A filing site that grades a fault wrongly is corrected by the owner's edit, and the correction
  holds for every repeat.
- Severity does not yet order work. Until the priority scheme exists, a Critical fault is surfaced
  but not acted on faster.

## Not changed by this decision

- The `### Missing capability` section an agent ends its output with. It names an ability the agent
  lacks (a tool, a credential), which is a fair use of the word, and it is an output contract
  `consumer/abilities.py` parses.
- The `clear-blocked` skill's "Capability" class. It classifies items blocked on a person across
  repos, keyed to the fleet dashboard's register, which lives outside this repository.
- Closed `CAPABILITY:` issues and past changelog entries.

## Not decided here

- Severity for the fleet's other self-filed work (prosecutor findings, remaining-scope follow-ups).
  That is the priority scheme's decision.
- Whether a fault's severity should rise when many items wait on it.
