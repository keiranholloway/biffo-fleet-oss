---
name: biffo-feature-plan
description: Scope a feature for an EXISTING Biffo repo — template, platform, sibling or plugin — research it against the real code, and file it as a biffo-fleet-v2 epic (the full breakdown in its body, which the fleet's planner proposes for the owner's **Approved** reply) that the fleet then builds through its own existing pipeline. Use when the user says "/biffo-feature-plan <repo> <feature>", "plan <feature> for <repo>", or wants a functional requirement turned into trackable, buildable work. For a NEW sibling app use /biffo-sibling-plan; for a NEW plugin use /biffo-plugin-plan.
---

# biffo-feature-plan

Turns a feature into an epic biffo-fleet-v2 can actually build.

This is the third member of a family. `/biffo-sibling-plan` plans a **new sibling app**;
`/biffo-plugin-plan` plans a **new plugin**; this plans work **inside a repo that already
exists** — the template, a platform, an existing sibling, or an existing plugin.

This skill's whole build-handoff step (Step 6 below) targets the fleet's actual
mechanism; nothing reads the labels or conventions of any earlier orchestration.

**Everything it produces must be closeable.** A feature-sized issue handed to a builder
produces a PR that merges and an issue that stays open, which re-ranks and is dispatched
again. Measured on an earlier estate: fifteen such issues consumed 13.2M tokens across
four to nine agents each, and seven of the nine largest were still open.

## Why Plan Mode, not a custom confirmation loop

Use `EnterPlanMode` to research and `ExitPlanMode` to present. It is the mechanism the owner
already trusts, it hard-blocks code changes until approved rather than relying on this skill
to behave, and it is less to build. Persist the approved plan to a real file immediately
afterwards — the plan-mode artifact is session-scoped and a later step will need to read it.

## Step 0 — Check the placement, and that the target repo is actually onboarded

**This skill can be the wrong tool, and saying so is a valid outcome.**

Ask whether the work genuinely belongs in an existing repo:

- Is it **selectable and installable into various different platforms**? That is a **plugin** —
  stop and use `/biffo-plugin-plan`.
- Does it need its **own deployable**, served at its own path? That is a **sibling** — stop
  and use `/biffo-sibling-plan`.
- Otherwise it belongs in an existing repo. Continue.

**The placement policy, which cannot be read off the ADRs:**

> Default to CRM sections and require a **positive argument** for a sibling — not the
> reverse. *"This module has an HQ authoring audience" is not that argument.*

An ADR in a platform repo may still **read** as a sibling decision when its reversal is in an
Amendment at the top and its title was left deliberately wrong. Cite the policy, never the
ADR titles.

If placement is genuinely unclear, say so and stop. A wrong placement is expensive to unpick
— *"lifting a panel into a new app later is smaller than unpicking a sibling nobody wanted."*

**Also confirm the target repo is actually onboarded onto biffo-fleet-v2** —
`grep '^<owner>/<repo>$' enabled-repos.txt` in `biffo-fleet-v2`'s own checkout, and confirm
it has the canonical label set (`consumer/labels.py`'s `CANONICAL_LABELS`, at minimum
`epic` and `needs-human`). If it isn't onboarded, run `/onboard_repo` first — Step 6
below depends entirely on biffo-fleet-v2's own epic mechanism existing and working in that
repo, and nothing else will pick this work up otherwise.

## Step 1 — Gather inputs

- **Target repo** — where the work lands.
- **The feature** — a PRD functional requirement, an issue, or a description.
- **Any existing issue** it should be filed against, so this does not duplicate one. If this
  is superseding a `needs-human` issue that reserved a decision this session is now making,
  plan to close that issue at the end, referencing the new epic.

If the feature is an existing issue, read it and its comments first. It may already carry a
state capture from earlier work.

## Step 2 — Clarify success criteria before researching

Ask what "done" looks like **in observable terms** — a page rendering a value, an endpoint
returning a shape, a role denied a read. Not "implement X".

If the user cannot state it, that is the finding: the feature is not ready to plan, and
planning it anyway produces milestones nobody can verify.

## Step 3 — Enter Plan Mode and research the real repo

```
EnterPlanMode
```

Research against the code as it is now, not as the issue describes it. Establish:

- **What already exists.** Tables, routes, components, tests. A surprising amount usually
  does.
- **The cross-repo boundary.** Compute ownership by **longest matching prefix** in
  `core-manifest.json`, on a tie user-owned wins. Do not reason from the directory name: two
  files in the same directory can have opposite answers. A change written into an instance
  for template-owned code is silently reverted by the next `biffo core upgrade`.
- **What is already in flight** — open PRs touching this ground.
- **The data-model boundary**, if the feature touches the database.

Parallelise the research across sub-agents where the areas are genuinely disjoint.

## Step 4 — Draft the plan

Follow the estate's implementation-plan shape:

```markdown
# Feature: <name>

## Summary
## Success criteria          ← observable, from Step 2
## Scope / explicitly deferred
## Current state             ← what already exists, so nothing is rebuilt
## Cross-repo boundary       ← computed, not inferred
## Milestones
## Testing plan
## Rollout
```

### What makes a milestone valid

Every milestone must satisfy **all four**, or it is not a milestone:

1. **One builder reaches done in one dispatch**, inside budget — roughly 80k tokens scoped,
   250k for schema or RLS work. If it cannot, slice it further or say so.
2. **Done is observable -- and split by when it can be checked.** Write two lists:
   - `Done when (pre-merge)` -- what the implementer and prosecutor can verify in a checkout
     (tests, a fail-first check, a command's output).
   - `Verified after merge (fleet-owned)` -- anything that only exists after merge: a release,
     a deploy, a live run, another repo adopting it. The fleet verifies these itself.
   Never put a live/post-merge item in the pre-merge list: an agent that cannot run it
   dead-ends the issue at `needs-human` with nothing for a human to decide.
3. **It is independently mergeable.** It must be able to land on `dev` on its own. If two
   milestones must land together, they are one milestone.
4. **It is honest about partial value.** A milestone shipping a table with no reader is
   legitimate *only* if the plan says the reader is the next one.

### Partition by what each milestone READS

Milestones may be built in parallel, so they must be read-disjoint. A shared parent
directory counts as an overlap even when the filenames differ — two files in one directory
are usually one interacting system.

**Slicing by layer** (schema / API / UI) produces milestones that all read the same domain
directory and cannot run together, and that are rarely independently mergeable.
**Slicing by capability** — one thin path through the layers — usually produces both.

Prefer the second.

## Step 5 — Present for approval

```
ExitPlanMode
```

with the full plan **and** an explicit list of exactly which milestones will exist and
where: *"1 epic + 4 milestones in `<platform-repo>`, 1 in `biffo-template`."*

This is the single review point. Approval authorises Step 6 directly; there is no second gate.

## Step 6 — File it as a biffo-fleet-v2 epic, then persist the plan

**Do not create milestone issues, and do not post a plan comment yourself.** biffo-fleet-v2
owns both. Triage sends a new epic to the planner (`dispatch_planner()`), which posts the
`Epic decomposition proposal` comment and labels the epic `needs-human`, the plan decision.
The owner's **Approved** reply then creates the milestones (`process_plan_approval()`).
A hand-posted plan comment breaks this either way:
- **Posted before triage:** the planner skips (a plan comment already exists), so the epic
  never reaches `needs-human`, and **Approved** is ignored as "not parked".
- **Posted after:** it is read as an owner amendment and triggers a re-plan.

So hand over the decomposition through the epic **body**. The planner turns it into the
proposal.

**1. Open the epic.** Title `<Feature Name>`, label `epic` only, body = the approved plan.
- Its `## Milestones` section must carry each milestone **in full**: the body an implementer
  will receive, both done-lists (`Done when (pre-merge)` / `Verified after merge
  (fleet-owned)`), and its dependencies by milestone position. The planner reproduces
  detail that is there; it summarises detail that isn't.
- Name an external dependency as `owner/repo#N`. The planner makes it an
  `Existing: owner/repo#N` milestone that others depend on.
- Strip session-only instructions (filing steps, "don't approve until...") from the body.
  The fleet re-reads it.

**2. Validate the fleet's proposal** once it appears (~1 min). From the deploy clone
(`~/.local/share/biffo-fleet-v2/deploy`), run `uv run python -c` on the **newest**
`Epic decomposition proposal` comment with `consumer.epic.parse_plan_comment(text)`,
`parse_plan_dependencies(text)` and `parse_plan_existing(text, "<owner>/<repo>")`. Check the
milestone count, the dependency map and the existing map against the approved plan.
- In a `Depends-on:` line, **both `M3` and `#3` mean plan position 3** (`DEPENDS_ON_REF`).
  A real issue number there is a bug in the proposal.
- The epic should carry `needs-human`. No phase label is needed: `epic-plan-proposed` and
  `epic-approved` are not read by the consumer.

**3. If the proposal deviates**, comment the specific change in prose
("Requested change to the plan: ..."). That re-plans with your comment as the amendment.
Re-validate the new newest proposal as in 6.2. Editing an older comment changes nothing,
because `find_latest_plan_comment()` orders by creation.

**4. Commit the plan** to `docs/implementation/NNNN-<slug>/README.md` in the target repo
(next free number), via a PR off the default branch with `Part of #<epic>`. The plan-mode
artifact is session-scoped; this is the durable copy builders read. Never merge it yourself.

**5. If this supersedes an existing flagged issue**, close it now with a comment
referencing the new epic number.

## Step 7 — Hand off

Tell the user plainly: **reply `Approved` on the epic** when they're satisfied with the
decomposition. A bare affirmation (`Approved`, `LGTM`, `accepted`; see
`ACCEPTANCE_COMMENT`) on an epic at the plan decision runs `process_plan_approval()`, which
creates the milestone issues (each carrying `Part of #<epic>`). The triage → ready →
implement → prosecute → merge pipeline then takes each one from there. To change the plan
first, they comment the change in prose and the fleet re-plans.

**Never post the `Approved` reply yourself**: it is the owner's decision, and text under the
owner's account is an instruction to the fleet.

The epic itself is never dispatched. When its milestones have all closed, the closer checks the
epic's own body and Done-when (the verifier first for live items): it closes the epic if they are
met, or files what is missing as a new milestone. Milestones merging alone never closes it.

**Do not build anything.** This skill plans.

## Never

- **Never close an epic because its milestones merged.** Merged is not delivered — each
  milestone still faces the prosecutor, and a `SURVIVES-INCOMPLETE`/`SURVIVES-UNRUN`
  verdict obliges verification before anything is treated as done.
- **Never file a milestone whose done-condition you could not write.** If you cannot state
  what will be observably true, you do not understand the work well enough to file it.
- **Never plan around a placement you are unsure of.** Stop and ask.
- **Never mint a new label to track feature membership.** The epic issue number is the one
  authority, via each milestone's `Part of #<epic>` body line — a minted label is a second,
  session-derived spelling of a number that already exists.
- **Never skip the current-state research.** Filing a milestone for something that already
  exists is the most expensive kind of wrong.
- **Never create milestone issues or post a plan comment from this skill.** That is Step 6's
  whole point: put the decomposition in the epic body, let the fleet's planner propose it,
  and let the owner's `Approved` reply create the milestones.
