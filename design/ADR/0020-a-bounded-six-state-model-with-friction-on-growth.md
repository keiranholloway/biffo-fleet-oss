# ADR-0020: Every work item is in one of six states, and every fleet vocabulary is a hard-bounded set that grows only with owner sign-off

**Status:** Accepted 2026-10-01 by Keiran Holloway (owner). It formalises the
[Fleet consolidation plan](https://claude.ai/code/artifact/3c882a78-019a-4695-8c50-585a9d7754ac),
which the owner reviewed the same day.
**Date:** 2026-10-01
**Amended:** 2026-10-15 by [Amendment 1](#amendment-1-2026-10-15-a-person-sees-only-decisions-and-every-wait-ends-met-or-impossible), accepted by the owner. It amends §1, §3, §4 and §5. Also amended 2026-12-03 by [Amendment 2](#amendment-2-2026-12-03-no-agent-run-starts-or-ends-outside-one-gate), accepted by the owner. It amends Amendment 1 (A1 and A5) and §9. Where an amendment disagrees with earlier text, the amendment wins.
**Deciders:** Keiran Holloway (owner)
**Restores and enforces:**
ADR-0019 (issue state is a closed set driven by GitHub events).
ADR-0019 decided that issue state is a closed, enumerated set driven by GitHub events. This
repository was built as its successor, but it never adopted the full state set. Its README still
lists the seven-state machine as out of scope. In the gap, state grew one mechanism at a time
with nothing to stop it. This ADR keeps ADR-0019's intent, reduces its seven states to six (see
the mapping in Decision §1), and adds the one thing ADR-0019 lacked: a bound that is enforced
in code, so the set cannot grow by itself.
**Builds on:**
ADR-0017 (outbox state is a canonical enumerated fact):
a canonical table, a mechanical extractor, and CI-enforced exhaustiveness in both directions.
This ADR applies that pattern to every vocabulary the fleet uses, not just one.
**Concerns:** biffo-fleet#236 (hard bounds), #229–#232 (the waiting-on core and its triggers,
parked under the moratorium), #169 and #173 (fixes that closed while their own live instances
still failed), and the owner's own words on 2026-10-01: *"I want to make sure that we have a
finite set of permutations which cannot grow by itself. Creating hard-bounds. If we need to
extend these bounds then there needs to be some friction there (a review process +
justification + human sign off). Instead of just letting this self-managed (which clearly
doesn't work)."*

ADRs 0001–0019 live in the `docs/ADR` directory of the predecessor repository, biffo-fleet-old.
This is the first ADR in this repository. The numbering continues that series.

---

## Amendment 1 (2026-10-15): a person sees only decisions, and every wait ends met or impossible

**Status:** Accepted 2026-10-15 by Keiran Holloway (owner).
**Amends:** ADR-0020 §1 (the `NEEDS_HUMAN` mapping), §3 (rule 3 and the capability-failure paragraph), §4 (when conditions are validated) and §5 (the check pass and the liveness alarm).
**Supersedes:** the escalation options of the owner's 2026-10-14 stall decision (`STALL_ESCALATE_SECONDS`, biffo-fleet#813). The 48-hour bound itself stays. See A4.
**Concerns:**
- biffo-fleet#845 (implementation conformance to §1, §3 and §5);
- #835 and #838 (stall escalation);
- #840 and #843 (dropped and unrecorded waits);
- the owner's words on 2026-10-15: *"if it comes to a human a decision must be required. If there is no decision, then it should be executed by the fleet. If the fleet can't do something because a precondition is not met, it should go into wait until it is met. If the precondition CANNOT POSSIBLY be met ever, then it needs to go to a human. Then it is a decision ... Redesign or close this issue."*

### Context

ADR-0020 requires every state to have an exit (§1) and says a capability failure is never a `DECISION` (§3). Most of the stuck items on 2026-10-15 were implementation breaches of those rules, tracked in biffo-fleet#845. Three cases are different: in each, a correct implementation of the ADR as written still leaves an item with no exit.

1. **Same-repo `item(...)` waits have no backstop (§5).**
   - The check pass "evaluates only the `check(...)` and cross-repo `item(...)` conditions". A same-repo item wait relies on one event arriving *and* its re-check succeeding. §3 rule 3 runs a re-check only "when a condition flips", and nothing covers a flip whose re-check failed.
   - Live: biffo-platform#337, an epic left waiting on its own milestones.
     - Its milestones #344 and #420 are both in biffo-platform. The close event for #420 was delivered, and the re-check hit a transient read failure ("closure check not run").
     - The duplicate event was dropped as "already being re-checked".
     - Nothing will re-read it before a poller restart.
2. **A condition that never flips has no time-bound exit (§3 rule 3, §5).**
   - The budget counts re-checks, and re-checks happen only on a flip, so a condition that never flips never spends its budget and never becomes a `DECISION`.
   - The liveness alarm is "an alarm, not a re-processor".
   - Live: biffo-plugin-idea-scout#197, #187 and #178 waited from 2026-10-11 with nothing able to move them. The owner's 48-hour rule of 2026-10-14 was added to fill this gap, but ADR-0020 was never amended.
3. **A condition that becomes impossible after it was written (§4).**
   - §4 validates a condition only "when it is written". The ADR does not say what happens when a target later reaches a state where the condition can never become true, such as an issue closed as not planned, or an archived repo.
   - The implementation improvised a bare `needs-human` ("its PR closed without merging") with no question: biffo-platform-app#126.

The 48-hour rule's options (`Re-run`, `Keep waiting 48h`, `Close as not needed`) are not decisions either. Two of them are the fleet's own work handed to the owner.

### Decision

#### A1. The disposition rule (replaces the §1 `NEEDS_HUMAN` mapping and §3's capability-failure paragraph)

When an item cannot move forward, it goes to exactly one of these:

1. **No decision is needed: the fleet does it.** It is never handed to a person.
2. **The fleet cannot do it because a precondition is not met: `WAITING` on that precondition.** The precondition is recorded as an observable condition (`item`, `event` or `check`, §2).
   - A missing fleet capability is itself a precondition: `WAITING(item: <fleet-gap issue>)`, filed once and reused.
   - The fleet builds the gap like any other work.
3. **The precondition can never be met: a `DECISION`.**
   - The question states why it can never be met, with the evidence.
   - It has exactly two options:
     - **Redesign:** the owner supplies a different approach. The item goes back through triage with it. Triage decides whether it is one issue or needs planning; only then does the planner run.
     - **Close:** the item closes as not possible. Every item waiting on it is re-checked at once, under A2.
4. **A choice the owner has reserved stays a `DECISION`, as today:** plan approval, a bounds extension, a reserved decision. Each carries its question and options.
5. **A PR closed without merging, by anyone other than the fleet: a `DECISION`.** (owner, 2026-10-15: "ask human.") A closure the fleet did not make carries intent the fleet cannot read. The question quotes the closure, and the options are:
   - **Redo:** the fleet runs the item again from triage.
   - **Wait on:** the owner names the precondition in the reply, and the item waits on it under A1.2.
   - **Close:** the item closes as not needed.

   A PR the fleet closed itself (superseded or replaced) is not a decision. Its item follows its replacement.

Nothing else reaches a person. A `needs-human` item with no question and options is a defect. It is caught by the CI guard and the liveness alarm (see Compliance), and is never a state the fleet may write.

#### A2. "Can never be met" is a closed list, checked on every re-check (extends §4)

§4's validation now runs when a condition is written *and* on every re-check. A condition is impossible only when one of these holds:

- its target was closed as not planned, with no replacement named on it;
- its target is in a repo that is no longer enabled, or is archived or deleted;
- its check names something that can no longer exist, such as a workflow file removed from the default branch or a deleted parameter path;
- re-validation under §4 now refuses it: the target no longer exists, or it would form a cycle.

Anything not on this list is *not met yet*, and the item keeps waiting. Growing the list needs the same friction as any bounded vocabulary (§6).

A target closed as a duplicate is not impossible. The fleet re-points the wait to the duplicate's original (A1.1).

#### A3. Every wait is re-checked by the check pass, wherever its target lives (amends §5)

- **Events speed things up; the check pass is the guarantee.**
  - Each pass evaluates every condition of every item in `WAITING`: `item`, `event` and `check`, in the same repo or across repos. It remains bounded to the live `WAITING` set.
  - A condition that cannot be read is `UNKNOWN`, never false, and is read again on the next pass.
  - A re-check that raises is retried on the next pass. It is never dropped.
- §3 rule 3 still holds: a re-check whose conditions have not changed does nothing and spends no budget.

#### A4. A wait that has not moved for `STALL_ESCALATE_SECONDS` is re-assessed, not handed over (supersedes the 2026-10-14 options)

At the bound (48 hours, unchanged), the fleet re-assesses the chain's root:

- **(a) Impossible** under A2: the A1.3 decision.
- **(b) Possible, but nothing is working towards it,** for example a fleet-gap issue that is not being built, or a target sitting `ready` and unclaimed: the fleet acts on the target. That is A1.1, because no decision is needed.
- **(c) Possible, and waiting on something outside the fleet with no expected time:** the item stays `WAITING` and is shown on the dashboard's stalled-chain view, with its condition and age (stop and show, 2026-10-10). It is not handed to a person, because there is nothing to decide.

`Re-run`, `Keep waiting 48h` and `Close as not needed` are withdrawn as decision options.

#### A5. A retry runs only when something changed (amends §3 rule 3; owner, 2026-10-15)

An automatic re-dispatch of the same agent on the same item runs only when its inputs differ from the failed attempt's. Examples:
- a newer CI result;
- a fresh runner after an infrastructure fault;
- a closed blocker;
- evidence the failed attempt's brief lacked.

Each attempt's inputs are fingerprinted in the item's record. A retry with a matching fingerprint is not dispatched; the item takes A1.2 (wait on the precondition the failure named) or A1.3 instead. The existing budget still applies.

#### A6. The liveness alarm covers every non-terminal item (clarifies §5)

The alarm also reports:
- a `WAITING` item none of whose conditions can still flip;
- a `needs-human` item that is not a `DECISION`.

It stays an alarm, not a re-processor. With A1–A4 in place, a finding means a defect in the fleet, not a normal state.

### Bounds impact

- No new state, label, condition kind or check primitive. `STALL_ESCALATE_SECONDS` keeps its value.
- The decision options change. The three 2026-10-14 stall options (`Re-run`, `Keep waiting 48h`, `Close as not needed`) are withdrawn. A1.3 adds `Redesign` and `Close`; A1.5 adds `Redo` and `Wait on` and reuses `Close`. That is a net growth of one option, needing the owner's sign-off under §6.
- The A2 list is a new bounded vocabulary of four entries, registered in the bounds manifest.

### Compliance

- **CI guard:** fails if any route in `consumer/routes.py` maps to `needs-human` other than as a `DECISION`, or if any code path writes the `needs-human` label other than through the decider with a question and two or more options. It enumerates the allowed writers.
- **Conformance test:** every `WAITING` record written by `transition()` carries at least one condition.
- **Scenario checks (§9):**
  - a same-repo item wait whose close event is dropped is released by the next check pass;
  - a target closed as not planned produces the A1.3 decision with exactly `Redesign` and `Close`;
  - a fleet PR closed unmerged by the owner produces the A1.5 decision with exactly `Redo`, `Wait on` and `Close`;
  - a 48-hour stall whose root is a `ready` fleet-gap issue dispatches that issue rather than parking anything.

### Consequences

- **Positive:**
  - The owner queue holds only decisions.
  - "A comment here runs it again" disappears.
  - A lost event or a transient error costs at most one check-pass interval.
  - The 48-hour bound now finds work for the fleet instead of work for the owner.
- **Negative and risks:**
  - The check pass reads more items each interval: the whole `WAITING` set instead of a subset, so API budget is spent. It stays bounded to `WAITING`, and the rate limit is shared with the owner's own reads.
  - A2's list is deliberately short. An impossible condition outside it waits until A4(c) shows it on the dashboard, rather than being reported to the owner early.

### Owner answers (2026-10-15)

1. **A4 replaces the escalation options of 2026-10-14:** accepted. A stalled root that is still possible stays `WAITING` and is shown on the dashboard.
2. **A PR closed without merging** is flagged to the owner as a decision (A1.5).
3. **A Redesign answer** goes back through triage as an issue, and to the planner only if triage says it needs planning (A1.3).

## Amendment 2 (2026-12-03): no agent run starts or ends outside one gate

**Status:** Accepted 2026-12-03 by Keiran Holloway (owner).
**Amends:** Amendment 1, A1 (what reaches a person) and A5 (a retry runs only when something changed), and §9 (validation).
**Concerns:** #947, #948, #949, #742, #926, #927.

### Context

ADR-0020 already says that a person sees only decisions (A1) and that a retry needs a changed input (A5). On 2026-12-03 the fleet broke both, because each agent module and each re-check path applies the rules itself:

- 16 agent runs were killed at their time limit between about 09:50 and 16:00. PR #937's killed review became a question for the owner, with no decision in it.
- The closer ran and was killed on some-owner/some-repo#337 seven times in the day.
- #902, #915 and #923 were finished, with no defect found, but stayed open because their live item could not be judged by the fleet's own check.
- Restarts for fleet merges deferred agent work in every repo, 12 times.

Fixing each path as it is found (Option 1 of this ADR, "keep fixing symptoms") leaves the next path free to break the rules again.

### B1. A run without a verdict is not a result

A timeout, memory kill, crash, empty output or missing verdict line says nothing about the work. It never produces a `DECISION`, and never counts as evidence for or against the item. It is retried once, as an infrastructure fault under A5. After that the item waits on a fleet-gap issue (A1.2), which must be able to close without the stalled item closing first.

### B2. One gate starts and ends every agent run

- Every dispatch of every agent goes through one function. It takes the item, the agent and the input fingerprint, and it alone decides whether the run starts.
- It refuses a run whose fingerprint matches a run that already ended, except for B1's single retry.
- A poller restart, a check pass or a repeated webhook is not a changed input.
- Every run's end goes through the same gate, which records it and picks the route from one table.

### B3. Every done-when item names its checker before work starts

- The checker is one of: fleet code, an agent, or the owner. Triage and the planner assign it.
- An item nobody can check is rewritten, or raised as a decision, before any implementer runs.
- An item checked by fleet code is judged by that code alone.

### B4. Fleet upkeep does not stop other work

- A self-deploy restart is batched (#949).
- No single agent run may hold up work in another repo for longer than the drain limit.

### B5. Enforced by CI, not by memory

- A guard fails the build if an agent is started, or a run without a verdict is routed, anywhere but the gate.
- The guard lists the allowed call sites in `fleet-bounds.yml`. Adding one is a bounds change (§6).

### B6. Measured on the dashboard (§9)

| Measure | Target |
|---|---|
| Runs repeated with an unchanged fingerprint, beyond B1's retry | 0 |
| `needs-human` items with no real decision | 0 |
| Runs ended without a verdict, by agent and repo | shown, with the trend |
| Items with a merged PR and no defect found, still open after 24 hours | shown, with the reason |

### B7. A usage limit is a fleet-wide pause, not a result

Added by #982, whose sign-off the owner gave for its bounds.

- A Claude usage limit, rate limit or overload ends every run in every repo and has a known end. Fleet code recognises it at the end of every run.
- Such a run is not an attempt, and B1's retry does not apply to it. Nothing about the work is recorded, and the item keeps the state it was claimed from.
- The first one sets one pause until the reset time (30 minutes when none is given). No agent starts while it holds, and the poller resumes by itself two minutes after the reset, across restarts.
- The dashboard shows the current pause and the limit hits of the last 7 days.
- The owner is asked only when there is a decision: hits on 3 or more of the last 7 days, or one pause longer than 6 hours. One issue, reused: **Upgrade the plan** / **Lower `FLEET_MAX_CONCURRENCY`** / **Accept the pauses**.

### Bounds impact

- No new state, label, condition kind, verdict token or decision option.
- One new bounded set: the gate's allowed call sites (B5). It needs the owner's sign-off under §6.
- One new numeric cap: one retry for a run without a verdict (B1).
- B7 adds one record (the pause) and two numbers (3 days in 7, 6 hours). No new state, label, verdict token or decision option.

### Compliance

- The CI guard in B5.
- Scenario checks: a killed prosecutor never reaches a person; a restart does not repeat a killed closer; an item with no possible checker never reaches an implementer.

### Consequences

- **Positive:** a new agent or re-check path gets the rules by default. Wasted runs and false questions become visible as numbers.
- **Negative and risks:** the gate is on the path of every run, so a defect in it affects everything. It is built behind the existing behaviour and moved over one agent at a time. A fingerprint that omits an input would hold back a run that should happen, so an owner comment always counts as a change.

### What #947, #948 and #949 already cover

- #947: B1, and B2 for runs that end without a verdict.
- #948: part of B3.
- #949: the batching in B4.
- Left for the epic: the rest of B2 and B3, the second point of B4, B5 beyond #947's guard test, and B6.

### Owner answers (timing)

The acceptance on #950 did not answer its two timing questions. The plan for #952 used these answers unless the owner changed them, and the owner approved that plan with no change (2026-12-04).

1. **The move to the gate, before or after the public release:** the ADR text comes first. The rest of #952 (the gate, the checkers, the cross-repo limit, CI enforcement and the measures) waits until the install epic #910 has closed, so the public release is not held up. #947 goes ahead now.
2. **Finished work still open after 24 hours** is shown on the dashboard.


## Context

### The pipeline converged; the decision layer did not

In the 24 hours from 2026-09-30 12:26 to 2026-10-01 12:26 UTC, the event pipeline got
measurably better:

| Measure | Before | After |
|---|---|---|
| SQS backlog, peak vs now | 245 messages | 0 |
| Effective worker concurrency | about 1 of 5 | 5 of 5 |
| Time to triage, p90 | 17.4 min | 1.2 min |
| Intake that is no-op noise, dropped at the edge | 0% | 76% |
| Merged fixes live without a manual restart | no | yes (self-deploy, #91) |
| SURVIVES-INCOMPLETE PRs merged | 0 of 11 | 7 of 11 |

Over the same window, the code that decides what happens to an item grew fast:

| Measure | Before | After |
|---|---|---|
| Core code, non-test lines | 4,489 | 11,242 |
| Modules | 24 | 52 |
| HTML state markers | 1 | 16 |
| Verdict and status tokens | 44 | 84 |
| `FLEET_*` switches | 1 | 14 |
| Event handlers | 4 | 7 |
| Agent types | 7 | 9 |

That growth came from 106 issues filed in biffo-fleet and 89 merged PRs. At least 37 of those
issues were filed by Claude during the owner's review session. About 9 of the 25 new mechanisms
caused a follow-on incident:

| Mechanism | Incident it caused |
|---|---|
| #84/#132 open-PR routing | #115 deadlocked behind PR #62; the link was re-applied on every claim |
| #93 closer pending rule | guessed a nonexistent repo; with #131, a dependency cycle re-asked the owner on example-platform#1457 |
| #95 re-evaluation pass | re-ran unchanged items at agent cost on every deploy |
| #110 freed-slot handoff | chained builds inside one message and starved the queue |
| #115 SURVIVES-INCOMPLETE merge | merged a destroy PR without the owner's approval trailer; infra deploys blocked |
| #152 tests | unmocked `gh` calls filed 5 spurious issues |
| #160/#164 test harness | a prosecutor test created #166; leaked temp dirs filled `/tmp` |
| #192 fail-closed path | one gap filed 4 times into 4 repos |
| #53 remaining-scope forks | one owner-only step forked into a chain of duplicate issues |

Two fixes closed while their own named live instances still failed: #169 (biffo-template#2166 and
biffo-platform#180 still fail on pre-push hooks) and #173 (#126 still goes to the implementer).

The result for the owner: of the 32 items waiting on the owner at 2026-10-01 12:33 UTC, 3 (9%)
were real decisions. The rest were capability gaps, stale labels, or parks whose reason didn't
say what the owner was being asked to do. The queue fell after the first re-evaluation pass,
then grew back as new mechanisms parked work faster than it cleared. About a third of the final
count was created by that day's own changes.

### How the fleet represents state today

A read-only inventory of the deploy clone at `62d3b50` found that the fleet expresses one idea,
"this item is waiting", about 22 ways. Only one of them (issue `depends-on:`) is machine-tracked
from end to end.

| Area | Count | What it shows |
|---|---|---|
| Issue state labels | 4 | `awaiting-read-verification` has two meanings ("PR open" and "closer waiting"), told apart only by a comment substring |
| PR hold labels | 8 | used in 8 different, inconsistent "held" sets (sweep, builder, check-suite, stuck, re-evaluation…) |
| Epic labels | 5 | plus two ways to approve (label or comment) |
| HTML state markers | 16 | some are written and never read (`closed-by-fleet`, the issue-lane verifier marker) |
| Plain-text sentinels read as state | about 12 | comment headings that re-evaluation parses to decide what to re-run |
| Verdict tokens | 84 across 9 agents | routing scattered across about 10 modules |
| Triggers | 15+ | events, 3 cron sweeps, the post-deploy pass, handoff, startup tasks, owner comments |
| Routes into `needs-human` | 15 | about 3 are real decisions; the kind lives only in the comment heading |
| `FLEET_*` switches | 14 | all at their defaults |

Ten states can stick forever, because nothing moves an item out of them:

| # | State | Why it sticks |
|---|---|---|
| S1 | `fleet-v2-in-progress` after a crash | nothing clears it, and it holds one of the repo's 3 build slots |
| S2 | `awaiting-read-verification` after a human or auto-merge | the closer only runs when the fleet itself merges |
| S3 | confidence-merge pending marker | an inconclusive validation is never retried |
| S4 | `epic-active` | advances only if the last milestone closes through the post-merge closure check |
| S5 | an epic with no phase | only the manual epic sweep recovers it |
| S6 | `depends-on:` on a PR | never read, never cleared |
| S7 | comment-only waits (refused cycle, over-long label, remaining-scope pending) | the item carries no state at all |
| S8 | dead labels and markers | `epic-approved` left on; an open `deploy-failure` silently blocks every later filing |
| S9 | `needs-human` with no recognised comment heading | only the owner can revive it |
| S10 | loops with no escalation | e.g. ALREADY_DONE → `ready` → implement, every 30 minutes, indefinitely |

It also found three contradictions:

- The builder's out-of-scope linking promises never to park at `needs-human`, but the stuck-PR
  path parks the linked issue anyway (`consumer/poll.py:304` at `62d3b50`).
- The manual epic sweep strips the `needs-human` that epic completion adds on purpose.
- Red-check issues are created with `ready` already applied, which likely fires triage and
  implement at once.

### Why it happened

Each mechanism was a reasonable local fix for a symptom someone had just seen. None of them had
to justify its new state, marker, token, trigger or switch against the set that already
existed, because no such set was written down. ADR-0019 made the set closed on paper, but this
repository never imported its enforcement: no manifest, no guard, and, until 2026-10-01, no PR
CI and no branch protection on `main`. All 89 PRs merged that day went in without the unit
suite running in CI. A system that grows its own vocabulary without friction does not converge.
The last 24 hours are the measurement.

---

## Diagrams

The diagrams follow the [C4 model](https://c4model.com), drawn as Mermaid flowcharts in C4
notation (dark blue: person; blue: the system in scope; grey: external systems). Mermaid's own
`C4Context` type was tried and rejected because its labels overlap. Figure 1 is the C1 System
Context: the fleet as one box, with the people and systems it interacts with. Figures 2 and 3
are C1-level dynamic views of one issue's path through that context, today and under this
decision, with the steps numbered in order. They open the fleet box just far enough to show
where state is written; the orange boxes in Figure 2 are where today's divergence lives.
Figure 4 zooms inside the fleet box to show the state model itself.

### Figure 1: System Context (C1)

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 420}}}%%
flowchart TB
  owner(["<b>Owner</b><br/>[Person]<br/>Makes judgement calls and product decisions.<br/>Reviews bounds changes. Does nothing<br/>the fleet can do itself."]):::person
  github["<b>GitHub</b><br/>[Software System]<br/>The enabled repos (enabled-repos.txt): issues,<br/>PRs, labels, comments, webhooks, Actions deploy runs"]:::ext
  dashboard["<b>fleet-dashboard</b><br/>[Software System]<br/>Read-only observability: health, attention list,<br/>completed work, convergence scorecard"]:::ext
  fleet["<b>biffo-fleet</b><br/>[Software System]<br/>Event-driven agent fleet. Triages, builds, prosecutes,<br/>merges, verifies and closes work across the enabled repos.<br/>Edge (API Gateway, Lambda, SQS, eu-west-1) + workstation poller"]:::sys
  claude["<b>Claude Code</b><br/>[Software System]<br/>Agent sessions on the owner's subscription:<br/>triage, implementer, builder, prosecutor, rebaser,<br/>closer, verifier, planner, decider"]:::ext
  aws["<b>Estate AWS accounts</b><br/>[Software System]<br/>The deployed environments"]:::ext
  owner -- "Files issues; answers DECISIONs<br/>by comment or label" --> github
  owner -- "Reads health, attention list<br/>and scorecard" --> dashboard
  dashboard -- "Search API reads" --> github
  github -- "Webhook events" --> fleet
  fleet -- "Labels, comments, PRs,<br/>merges, closes" --> github
  fleet -- "Dispatches one agent<br/>per unit of work" --> claude
  fleet -- "Read-only checks: infra state,<br/>credentials, expiry" --> aws
  classDef person fill:#08427b,color:#fff,stroke:#052e56
  classDef sys fill:#1168bd,color:#fff,stroke:#0b4884
  classDef ext fill:#999,color:#fff,stroke:#6b6b6b
```

### Figure 2: The flow of an issue today (C1 dynamic)

There are many ways in and few ways out. Clocks and passes rediscover items, about 22 forms of
"waiting" exist, and 15 different routes reach the owner, mostly without saying what they need.

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 420}}}%%
flowchart TB
  owner(["<b>Owner</b><br/>[Person]"]):::person
  gh["<b>GitHub</b><br/>[Software System]<br/>issue, PR, labels, comments"]:::ext
  subgraph fleet["biffo-fleet [Software System]"]
    direction TB
    edge["Edge filter<br/>Lambda → SQS"]:::sys
    poll["Poller<br/>7 handlers"]:::sys
    clocks["Clocks and passes<br/>3 cron sweeps · post-deploy re-eval<br/>freed-slot handoff · startup tasks"]:::warn
    state["Item state, written from many places<br/>4 issue + 8 PR-hold + 5 epic labels<br/>16 HTML markers · ~12 comment sentinels<br/>84 verdict tokens routed in ~10 modules"]:::warn
  end
  claude["<b>Claude Code</b><br/>[Software System]<br/>9 agent types"]:::ext
  owner -- "1 · opens issue" --> gh
  gh -- "2 · webhook" --> edge
  edge -- "3 · queued event" --> poll
  poll -- "4 · triage, build, prosecute,<br/>rebase, verify, close" --> claude
  claude -- "5 · verdict" --> poll
  poll -- "6 · writes state" --> state
  clocks -- "7 · re-read state every<br/>30 min / every deploy" --> state
  clocks -- "8 · re-dispatch,<br/>often unchanged" --> claude
  state -- "9 · labels + comments" --> gh
  gh -- "10 · needs-human by 15 routes,<br/>~9% real decisions" --> owner
  classDef person fill:#08427b,color:#fff,stroke:#052e56
  classDef sys fill:#1168bd,color:#fff,stroke:#0b4884
  classDef ext fill:#999,color:#fff,stroke:#6b6b6b
  classDef warn fill:#b3541e,color:#fff,stroke:#7a3914
```

### Figure 3: The flow of an issue under this decision (C1 dynamic)

There is one writer, one routing table, and three ways to wait. Nothing runs on a clock except
the bounded check pass. Only a DECISION reaches the owner, and it always carries the question
and the options.

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 420}}}%%
flowchart TB
  owner(["<b>Owner</b><br/>[Person]"]):::person
  gh["<b>GitHub</b><br/>[Software System]<br/>issue, PR, labels, comments"]:::ext
  subgraph fleet["biffo-fleet [Software System]"]
    direction TB
    edge["Edge filter<br/>Lambda → SQS"]:::sys
    poll["Poller"]:::sys
    route["One routing table<br/>verdict → transition"]:::sys
    tx["transition()<br/>the only state writer,<br/>validated against fleet-bounds.yml"]:::sys
    wait["WAITING conditions<br/>item · event · check"]:::sys
  end
  claude["<b>Claude Code</b><br/>[Software System]<br/>agents"]:::ext
  aws["<b>Estate AWS</b><br/>[Software System]"]:::ext
  owner -- "1 · opens issue" --> gh
  gh -- "2 · webhook" --> edge
  edge -- "3 · queued event" --> poll
  poll -- "4 · one agent per<br/>unit of work" --> claude
  claude -- "5 · verdict" --> route
  route -- "6 · exactly one transition" --> tx
  tx -- "7 · one state label + one record" --> gh
  tx -- "8 · blocked: record conditions" --> wait
  edge -- "9 · an event flips a condition" --> wait
  wait -- "10 · bounded check pass,<br/>live WAITING set only" --> aws
  wait -- "11 · met → READY<br/>budget spent → DECISION" --> tx
  gh -- "12 · DECISION only:<br/>question + options" --> owner
  owner -- "13 · reply or label<br/>(an event, back to step 2)" --> gh
  classDef person fill:#08427b,color:#fff,stroke:#052e56
  classDef sys fill:#1168bd,color:#fff,stroke:#0b4884
  classDef ext fill:#999,color:#fff,stroke:#6b6b6b
```

### Figure 4: Inside the fleet box, the six-state model

```mermaid
stateDiagram-v2
  direction TB
  [*] --> NEW: issues.opened
  NEW --> READY: triage, buildable
  NEW --> WAITING: triage, blocked on conditions
  NEW --> DECISION: triage, a real choice
  NEW --> DONE: triage, already done
  READY --> WORKING: claim (lease)
  WORKING --> READY: lease expired
  WORKING --> WAITING: outcome, e.g. PR open, awaiting merge or verify
  WORKING --> DECISION: outcome needs a choice
  WORKING --> DONE: verified done
  WAITING --> READY: all conditions met
  WAITING --> DECISION: re-check budget spent, or invalid condition
  DECISION --> READY: owner answers
  DECISION --> WAITING: owner answers "wait for X"
  DECISION --> DONE: owner closes
  DONE --> [*]
  note right of WAITING
    item(ref, until)
    event(type, match)
    check(primitive, args)
  end note
```

Any state can go to DONE when a human closes the issue. That escape hatch is kept from
ADR-0019 and is never fought; it is left out of the figure for readability.

---

## Decision

### 1. Every work item is in exactly one of six states

Every issue, PR and epic carries exactly one state, plus at most one structured record. Every
state has defined exits, so none of S1–S10 can occur.

| State | Meaning | Exits |
|---|---|---|
| `NEW` | not triaged yet | triage → `READY`, `WAITING`, `DECISION` or `DONE` |
| `READY` | buildable now | claim → `WORKING` |
| `WORKING` | an agent holds it, under a lease | its outcome; lease expiry → `READY` |
| `WAITING(on: conditions)` | blocked on machine-checkable conditions | re-check when a condition flips |
| `DECISION(question, options)` | the only human state: choose, or do something only the owner can | the owner's reply or label |
| `DONE` | closed | none |

Capacity is not a state. An item whose repo is at its build cap, or that is held back by host
pressure such as `/tmp` filling up, stays `READY`.

How ADR-0019's seven states map onto these six:

| ADR-0019 | This ADR | Why |
|---|---|---|
| `NEEDS_TRIAGE` | `NEW` | renamed only |
| `READY` | `READY` | unchanged |
| `IN_PROGRESS` | `WORKING` while a lease is held; `WAITING(item: PR)` once a PR is open | ADR-0019 merged these two; today's label conflates them and S1 is the result |
| `AWAITING_READ_VERIFICATION` | `WAITING(item: PR merged)`, then `WORKING` while the verifier runs | the verifier is just an agent holding a lease |
| `AWAITING_LIVE_VERIFICATION` | `WAITING(event: the dispatched check completes)` | an event condition, not a state |
| `BLOCKED_ON` | `WAITING(item: …)` | ADR-0019 left open whether a chain is one target or a list; conditions are a list, depth-capped (§4) |
| `NEEDS_HUMAN` | `DECISION` | narrowed: a capability failure is never a `DECISION` (§3) |
| `DONE` | `DONE` | unchanged |

Today's concepts map like this:

- `awaiting-read-verification`, in both of its meanings, becomes `WAITING` on the merge or on
  the verifier.
- The 15 `needs-human` routes become `DECISION` for genuine choices, and `WAITING(item: <the
  fleet-gap issue>)` for capability failures.
- The 8 held-PR sets become one, because PRs carry the same states.
- The 16 state markers become 1 record marker. Dedupe markers stay, because they aren't state.
- An epic becomes an item `WAITING` on its milestones, which can close by any path, with
  `DECISION` for approval and validation.

### 2. WAITING has exactly three condition kinds, built from about six check primitives

| Kind | Waits for | Replaces today's |
|---|---|---|
| `item(ref, until)` | another issue or PR to close or merge, or a release that contains it | `depends-on`, `BLOCKED_ON`, open-PR routing, out-of-scope blockers, upstream template fixes, epic milestones, "PR open", SDK/core-v releases |
| `event(type, match)` | a GitHub event: a deploy run succeeding for a commit, a default-branch push, a check suite completing | `blocked-checks`, deploy and push waits |
| `check(primitive, args)` | a read-only check becoming true | credential files, infra state, token expiry |

Checks come from about six generic, parameterised primitives: `file`, `gh_api`, `aws`, `http`,
plus a couple of derived ones such as the edge Lambda hash. A new external condition is new
arguments to an existing primitive, not new code.

### 3. Five rules

1. **One writer.** Every state change goes through one `transition()`, which writes the label
   and the record together. Nothing else writes state.
2. **One routing table.** Every agent verdict maps to exactly one transition, defined in one
   place. A verdict missing from the table is a CI failure, not a fallback route.
3. **No loop without a budget.** A `WAITING` re-check runs only when a condition flips. After N
   failed attempts the item becomes a `DECISION` that names the question and its options.
4. **A fix is `DONE` only when its named live instances move.** A fleet fix closes on its own
   merge, and moves to `DONE` only once the live items it named have actually moved.
   Adoption by other repos is tracked by the adopters, never as a back-link from the fix. That
   removes the dependency-cycle class (#131 and example-platform#1457).
5. **Consolidation is net-negative.** Every consolidation PR removes more states, markers and
   code than it adds.

A capability failure is never a `DECISION`. When the fleet cannot do something, it files one
fleet-gap issue and the item waits on it with `WAITING(item: …)`. It does not ask the owner to
do the fleet's job.

### 4. Every condition is validated when it is written

A condition is refused, and the item becomes a `DECISION`, when any of these is true:

- the target does not exist, or is not in an enabled repo;
- the condition would create a cycle;
- the dependency chain would exceed the depth cap (proposed: 3);
- the re-check budget is spent (proposed: 3 attempts).

### 5. Triggers: events first, one bounded check pass, one liveness alarm

ADR-0019 §2 stands. Transitions are fired by native GitHub events, and owner comments and edits
are events (#76). This ADR extends ADR-0019's one deliberate exception, the bounded cross-repo
poll, into a single **check pass**. It evaluates only the `check(...)` and cross-repo
`item(...)` conditions of items currently in `WAITING`, never the whole backlog, and it fails
closed: a condition that can't be read is `UNKNOWN`, never false. A liveness alarm flags any
non-terminal item that has had no event for longer than expected. It is an alarm, not a
re-processor.

The three cron sweeps, the post-deploy re-evaluation pass and the freed-slot handoff are retired
as their paths cut over (§8). Each retirement deletes the old path in the same PR.

### 6. Every vocabulary is hard-bounded, and growing one needs friction (biffo-fleet#236)

Every vocabulary the fleet uses is a finite set, enforced by code: states, labels, markers,
verdict tokens, handlers, triggers, `FLEET_*` switches, agent types, condition kinds and check
primitives. Shrinking a set is free. Growing one needs a review, a written justification and
the owner's sign-off.

| Layer | What it does |
|---|---|
| Manifest (`fleet-bounds.yml`) | Lists every allowed member of every vocabulary, plus the numeric caps (chain depth, re-check attempts). Starts as a snapshot of today and only shrinks during migration. |
| Guard (required CI check) | Scans the code and fails on anything not in the manifest, and on manifest entries no longer in the code. It enumerates the allowed; it never lists the forbidden. |
| Ratchet | CODEOWNERS covers the manifest and the guard. `decide()` never merges a bounds change without the owner's approval on its current head; it raises a `DECISION` carrying a "Bounds change" justification, and merges once that approval is given. Agents report "bounds extension needed" instead of building it. |
| Runtime refusal | `transition()` and the label writers refuse anything not in the manifest, and file one capability issue. |
| CI gate (`ci.yml`) | Runs the unit suite and the guard on every PR, on hosted runners. |

A bounds-change justification states: what is being added; why the existing members can't
express it; which live items need it now; and what it costs.

Where this stands on 2026-10-01:

- `main` now requires a PR and code-owner review (0 approvals). That is inert until #236 adds
  CODEOWNERS, and then applies only to owned paths. Admins aren't bound, so the owner keeps an
  override.
- Once `ci.yml` is green, its jobs become required checks on `main`.
- #236 is the one owner-approved exception to the moratorium. It is waiting on `epic-approved`
  for its milestone plan. The owner reviews its starting manifest after it merges.

### 7. Convergence is measured in fleet-dashboard

The scorecard lives in fleet-dashboard, which is the one place fleet health is shown. It is one
panel with history in the existing collector, not a separate tool.

| Measure | Baseline (2026-10-01 12:33 UTC) | Target direction |
|---|---|---|
| Owner queue (items waiting on the owner) | 32 | down |
| Share that are real decisions | 9% (3 of 32) | up, towards 100% |
| Items in biffo-fleet's own queue | 8 | down |
| Re-parks after a fix landed (24h) | #126, biffo-template#2166, biffo-platform#180, example-platform#1457 | zero |
| Incidents caused by fleet changes (24h) | about 12 | zero |
| Core code, non-test lines | 11,242 | flat or down |
| Modules | 52 | flat or down |
| State markers | 16 | down to 1 |
| `FLEET_*` switches | 14 | flat or down |
| Condition kinds / check primitives | not yet built | stays at 3 / about 6 |
| Bounds manifest size | snapshot at #236 merge | down only |

If the owner queue and re-parks don't fall within a few days of the moratorium while complexity
holds, the problem isn't missing mechanisms, and adding more won't fix it. The baseline was taken
with a stop-gap script (`~/.local/share/biffo-fleet-v2/scorecard/`, read-only, on demand). That
script is retired once the panel ships.

### 8. Migration by subtraction, in gated steps

Each step has to show the scorecard holding or improving before the next one starts. The
observation periods and the success criteria are set in §9.

1. **Moratorium** (in force since 2026-10-01, and held until §9's evaluation passes). No changes
   to the fleet other than implementing this ADR. Small hygiene fixes to existing behaviour only,
   kept to a minimum. The waiting-on core and its triggers (#229–#232)
   are parked. Already merged before the stop: #192, #209, #212, #215, #228, #206, #207.
2. **Hard bounds** (#236): the snapshot manifest, the guard, CI, CODEOWNERS, the `decide()` rule
   and runtime refusal.
   *Gate:* a probe PR adding a fake label is red on the guard and isn't auto-merged.
3. **Shadow mode.** The consumer computes the model state for every live item alongside today's
   labels, read-only, and reports mismatches daily, for at least 3 days.
   *Gate:* every mismatch is understood and listed, as either a model gap (fix the model before
   going on) or a known legacy state (it maps).
4. **Cut over one path at a time**, in this order:
   1. the single `transition()` writer;
   2. the `WORKING` lease (fixes S1);
   3. the `WAITING` record and its re-check (unparks #229);
   4. `DECISION` as the only human state;
   5. merge-event closure for any merger (fixes S2);
   6. PR holds collapsed into one set;
   7. epics as items;
   8. events, owner replies and the check pass (unparks #230–#232).

   The owner moved `DECISION` ahead of merge-event closure on 2026-10-01, so the biggest
   owner-facing change lands about a week earlier. It depends on the single writer (1) and the
   `WAITING` record (3), not on closure (5).

   *Gate per path:* the old path is deleted in the same PR, the manifest shrinks, the named
   live items move as predicted, the path's scenario check passes (§9), and at least 48 hours
   of normal traffic show no regression before the next path starts.
5. **Fix-effectiveness gate**, from step 2 on: a fleet fix reaches `DONE` only when its named
   live instances have moved (rule 4). #169 and #173 are the first test cases.
6. **Exit.** The model is complete, the manifest is at its target (6 states, 3 condition
   kinds, about 6 check primitives, 1 state marker), and §9's evaluation has passed. The
   moratorium lifts. From then on, new capability comes only through bounds-change decisions.

### 9. Validation: what success means, measured on the estate's work, not the fleet's own

**What changes and what is measured are kept separate.** biffo-fleet and fleet-dashboard are
where the change happens: their items are the build of this ADR and its scorecard, and they are
excluded from the success measures. The other enabled repositories (20 on 2026-10-01) carry on
working as normal, and that work is the workload being measured. From 2026-09-24 to 2026-09-30,
biffo-fleet opened 74 issues about itself, against 95 opened across those 20 repositories
combined. On 2026-10-01 alone it opened 56 more. Measured on its own queue, the
fleet would be judging its reaction to its own changes. One biffo-fleet number is still tracked,
as a guard: how many issues the fleet files about itself.

**Phases:**

| Phase | Duration | What runs | What it gives |
|---|---|---|---|
| Baseline | at least 7 days, overlapping the build | today's model, unchanged under the moratorium, on normal work | the "before" numbers; 7 days covers one full weekly cycle of the owner's working pattern |
| Shadow | at least 3 days (§8 step 3) | both models on the same live items; the new one read-only | an item-by-item comparison; every disagreement explained before any cutover |
| Cutover | at least 48 hours per path, 8 paths (§8 step 4) | one path switched at a time | a per-path gate, including a scenario check |
| Evaluation | two consecutive 7-day windows after the last cutover | the complete model on normal work | the pass or fail decision |

The 2026-10-01 scorecard values in §7 come from an unusual day and are kept as a reference
only. The baseline phase replaces them.

**Scenario checks.** Some stuck states rarely occur in normal traffic. Examples are a crash while
an item is in `WORKING` (S1), and a PR merged by a human rather than the fleet (S2). At each path's
cutover, that path's scenario is triggered on purpose in an ordinary enabled repo, and the item
must move on as the model predicts. These checks reuse existing repos and need no new mechanism.

**Success criteria.** Rates are counted per item coming in, not as raw totals, because the
amount of work varies from week to week. Every item is counted, including any that the model
can't classify: an unclassifiable item counts as a failure, never as excluded. All thresholds
are proposed, for the owner to set (open question 2).

| Measure | Success (both evaluation weeks) |
|---|---|
| Items reaching `DONE` with human execution | ≤ 5% (see below) |
| Owner answers not honoured | 0 (see below) |
| Items waiting on the owner | below baseline, and not growing week over week |
| Share of those that are real decisions | ≥ 90% (2026-10-01 reference: 9%) |
| `DECISION`s that state the question and the options | 100%, checked mechanically |
| Non-terminal items with no event for over 24 hours, other than items validly `WAITING` | 0 |
| Items re-parked after their fix landed | 0 |
| Incidents caused by fleet changes | 0 in the final week |
| Issues the fleet files about itself | ≤ 20 per week (2026-09-24 to 2026-09-30: 74) |
| Open backlog in the measured repos | not growing |
| Agent runs per item reaching `DONE` | ≤ baseline; this catches loops |
| Complexity | the bounds manifest only shrinks; core code stays at or below 13,679 non-test lines (the size when the evaluation restarted; see below) |

**The complexity baseline was reset twice** (owner decisions). On 2026-10-04 it moved from 11,242 non-test
lines (the size on 2026-10-01) to 11,897 at `main` 6ed1923: the cutover paths were net-negative overall, but the
workstreams built before them and the fixes found during the cutover had added code. The first evaluation run
(started 2026-10-04 18:20 UTC) was stopped on 2026-10-06 after week 1 failed four measures, and the fixes made
before the restart left core code at 13,679 non-blank, non-test lines across `consumer/`, `webhook/` and
`verdict/` (fleet-dashboard's measure) at `main` 434c752. The owner set that as the cap when the evaluation
restarted at 2026-10-06 14:29 UTC, and the evaluation holds it flat or down from there.

**Human execution is counted, not hidden.** An item a human finishes by hand leaves the owner's
queue the same way an item the fleet finishes does, so the queue alone would score a manual
workaround as a success. Every item reaching `DONE` is therefore checked for execution by any
account other than the fleet's bot account: commits pushed to its branch, a merge, a
close, or a state or hold label changed. Answering a `DECISION` (a comment, or a decision label
such as `epic-approved`) is not execution. Actions taken through the owner's account by an
assistant session count as human execution, because the fleet didn't take them. All of this is
in GitHub's own event history, so the baseline can be backfilled.

**Workarounds during the moratorium are expected, and are its recorded cost.** While fleet
changes are frozen, the owner will sometimes have to work around a fleet gap by hand. Each one
is detected through the human-execution check above and listed in fleet-dashboard with the item
and the gap it covered. Nobody has to report it. The owner can add a one-line reason, but the
list doesn't depend on it. Every listed gap is then handled in one of two ways: it becomes a
named live instance for the cutover path meant to remove it (that path's gate requires the
instance to move), or it is raised in shadow mode as a model gap. The baseline's
human-execution rate therefore includes the moratorium's cost, and the evaluation weeks must
come in below it.

**Owner answers not honoured** counts each answered `DECISION` where the item came back to the
owner, or stayed held, with the same blocker, plus each shipped result that contradicts the
answer. The first part is mechanical; the second is flagged by the owner and counted. Example
from 2026-10-01: an owner decision on biffo-plugin-ideation#217 couldn't reach the rebaser,
because its brief carries no owner comments and it can't fetch them. The PR stayed in
`blocked-conflict`, and dev kept running the behaviour the decision rejected.

**Minimum volume.** A week in which fewer than about 30 items in the measured repos reach
`DONE` or a `DECISION` doesn't count towards the two windows. It is extended rather than passed.

**Stop rules:**
- If a cutover causes an incident, or the queue waiting on the owner grows for a week, that path
  is rolled back. Each cutover is reversible by design.
- The response to a failure is a change to the model, made through a bounds-change `DECISION`
  with the owner's sign-off. It is never a new mechanism.

**Confounders.** These are annotated on the dashboard, so that a bad week can be told apart
from a bad model:
- the owner's availability, since time spent in `DECISION` depends on the owner;
- outages, such as GitHub incidents or Claude session limits;
- unusual weeks of work, such as an epic-heavy week.

**Time frame.** That adds up to 7 days of baseline (overlapping the build), at least 3 days of
shadow, about 16 days of cutover, and 14 days of evaluation: **about 5 to 6 weeks** from the
start of shadow mode to a success decision. The quickest saving is a 24-hour gate for the
lowest-risk paths (the single writer, and collapsing the PR holds). That cuts about a week, and
is the owner's call (open question 3).

---

## Options Considered

### Option 1: Keep fixing symptoms one mechanism at a time (the status quo)

Rejected. This is what the last 24 hours did: 25 mechanisms, about 9 follow-on incidents, core
code ×2.5, and an owner queue that grew back. Each fix was locally reasonable, and together they
diverged. Nothing in this option changes the dynamic that produced the problem.

### Option 2: A catch-all sweep that re-evaluates everything parked

Rejected. The post-deploy re-evaluation pass (#95) is this option, already built. It re-ran
unchanged items at agent cost on every deploy, and it rediscovers state instead of tracking it.
ADR-0019 rejected periodic rediscovery for the same reason. A sweep also can't tell an item that
should move from one that is legitimately waiting, because "waiting" is written down 22
different ways.

### Option 3: Add the missing triggers and sensors (#229–#232 as filed)

Parked, not rejected. The triggers are right, and they reappear in step 4.8 of the migration.
Built on today's base, though, they would add a waiting-on record next to the 22 existing forms
of waiting, rather than replacing them. That is net-positive complexity on an unbounded
vocabulary. They resume once the model they plug into exists.

### Option 4: Rewrite the decision layer from scratch

Rejected. The pipeline (edge filter, SQS, the worker pool, self-deploy) converged, and a rewrite
would throw that away along with the sprawl. A big-bang cutover also has no shadow period, so
model gaps would surface as live incidents. Subtraction keeps what works and proves each step
before taking the next.

### Option 5: A bounded six-state model, reached by subtraction under hard bounds (chosen)

This option keeps the converged pipeline, restores ADR-0019's closed set with an enforced bound,
and makes growth an explicit owner decision instead of a side effect.

---

## Rationale

- **The bound is the missing piece.** ADR-0019 had the right shape, but nothing enforced it, so
  the set grew. ADR-0017 showed the enforcement pattern (canonical table, mechanical extractor,
  CI exhaustiveness both ways) working for one vocabulary. This ADR applies it to all of them.
- **Fewer, more general kinds beat many specific ones.** Three condition kinds with
  parameterised primitives cover every one of today's waiting forms. A new case is new
  arguments, not new code, so the set doesn't need to grow for ordinary new work.
- **Exits are what stop items sticking.** S1–S10 all have the same root: a state with no exit.
  Requiring every state to have defined exits, and every loop to have a budget, removes the
  class rather than its instances.
- **The owner's attention is the scarcest resource.** Making `DECISION` the only human state,
  with the question and options required, applies the owner's rule directly: *"If something
  comes to a human, it better be darn clear around what it needs the human to do."* Routing
  capability failures to fleet-gap issues applies the other half: *"The fleet needs to be
  autonomous. It can ask the humans to make a judgement call or product decision — but it
  needs to own the execution."*
- **Rule 4 closes the false-success gap.** #169 and #173 closed and their own live instances
  failed again. A fix that hasn't moved its instances isn't done.

---

## Consequences

### Positive

- The owner queue holds only real decisions, each with a question and options.
- No item can stick: every state has an exit, and every loop has a budget.
- Growth becomes visible and deliberate. Every new state, token or trigger arrives as a
  bounds-change `DECISION` with a justification.
- Less code, fewer modules and one marker instead of 16, which makes the fleet easier to
  reason about and to prosecute.
- The scorecard makes convergence a measurement rather than an impression.

### Negative and risks

- **Slower capability growth during migration.** The moratorium parks real improvements
  (#229–#232). That is the intent, but the owner will feel it. *Mitigation:* the moratorium has
  an exit criterion (§8 step 6) and a proposed review window (open question 2).
- **Friction can be bypassed.** Admins aren't bound by branch protection, and a bound can be
  quietly worked around, for example by encoding a new state in comment text. *Mitigation:* the
  guard scans for sentinels as well as labels, runtime refusal blocks unknown writes, and the
  scorecard tracks manifest size.
- **Shadow mode could find model gaps.** Some live item may not fit six states and three kinds.
  *Mitigation:* that is shadow mode's purpose. A gap is fixed in the model, through a
  bounds-change decision, before any cutover.
- **A one-at-a-time cutover takes longer** than a rewrite: about 5 to 6 weeks to a success
  decision (§9), with the moratorium held throughout. *Mitigation:* each step is
  independently valuable (S1 and S2 are fixed early) and independently reversible.
- **Two systems coexist during the migration.** Until each path is cut over, the old labels and
  the new model both exist. *Mitigation:* each cutover deletes its old path in the same PR, and
  shadow mode reports any disagreement daily.

---

## Compliance

- `fleet-bounds.yml` exists and is the single list of allowed members for every vocabulary in
  §6. The guard is a required check on `main`, and it fails both on a member used in code but
  missing from the manifest, and on a manifest entry no longer used in code.
- The manifest and the guard are covered by CODEOWNERS. No PR that changes either is
  auto-merged; `decide()` raises a `DECISION` carrying the justification instead.
- After cutover step 4.1, exactly one function writes state. A test asserts that no other module
  calls the label writers for state labels.
- Every agent verdict token appears exactly once in the routing table. A verdict with no row is
  a CI failure.
- Every `WAITING` record is validated at write time (§4). An invalid condition becomes a
  `DECISION`, never a silent wait.
- Every item that reaches the owner is a `DECISION` with a question and options. A `DECISION`
  missing either is a defect in the code that raised it.
- A fleet fix reaches `DONE` only after its named live instances have moved. The fix-
  effectiveness check names those instances and their observed state.
- Every consolidation PR shows its manifest delta and its code delta in its body, and both are
  net-negative.
- The scorecard panel in fleet-dashboard is updated on every collector run and keeps history.
  It reports §9's criteria separately for the measured repos and for biffo-fleet.
- The moratorium lifts only on a recorded pass of §9's evaluation: two consecutive qualifying
  weeks, with the numbers linked from the decision.

## Open questions for the owner

1. **Numeric bounds:** the maximum dependency-chain depth (proposed 3) and the re-check attempts
   before a `DECISION` (proposed 3).
2. **Validation thresholds** (§9): the success values in the criteria table, the minimum
   weekly volume (proposed about 30 items), and the fleet's self-filed issue ceiling (proposed
   20 per week).
3. **Gate length:** 48 hours per cutover path, or 24 hours for the lowest-risk paths.
4. **#236's starting manifest:** reviewed by the owner after it merges.

Decided on 2026-10-01: the moratorium stays in place, with no changes to the fleet other than
implementing this ADR, until §9's evaluation passes.

## Related Decisions

- ADR-0019 (issue state is a closed set driven by GitHub events)
  — the closed, event-driven issue-state set this ADR restores, reduces from seven states to
  six, and enforces. Its trigger table and its human-close escape hatch stand.
- ADR-0017 (outbox state is a canonical enumerated fact)
  — the canonical-table pattern this ADR applies to every vocabulary.
- ADR-0018 (completed work is closed by derivation)
  — completed work is closed by derivation. Its closure-evidence classes are what `WAITING`'s
  verify conditions consume, and rule 4 extends it to fleet fixes.
- ADR-0008 (one authority per fact)
  — one authority per fact. The state record written by `transition()` is that authority, and
  labels are its cache.
- biffo-fleet#236 — hard bounds: the manifest, guard, CI and ratchet in §6.
- biffo-fleet#229–#232 — the waiting-on core and its triggers, parked under the moratorium and
  resumed at migration steps 4.3 and 4.8.
