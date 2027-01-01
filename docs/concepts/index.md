# Concepts

## Items and states

The fleet works **items**: issues, pull requests and epics. An issue is in exactly one of four
states, shown as a label, or it is closed:

| State | Label | Meaning |
|---|---|---|
| Ready | `ready` | Triaged and buildable. The next free slot claims it. |
| Working | `fleet-in-progress` | An agent holds it under a lease. If the lease lapses it returns to ready. |
| Waiting | `waiting` | Blocked on conditions. When they are met, its next step runs. |
| Needs a person | `needs-human` | The fleet stops. A person decides or clears it. |

Pull requests carry no separate state machine: what happens next is derived from GitHub each
time an event arrives (checks, reviews, the prosecutor's verdict, mergeability).

## Agents and verdicts

An **agent** is a Claude Code subagent with a written brief and a permission scope. Each ends its
output with `VERDICT: <TOKEN>`. The token set per agent is bounded. A **route** maps every
(agent, outcome) to exactly one transition. Agents never write labels or push themselves: a
deterministic step commits, pushes, comments and labels after validating the output.
See [Agents](../reference/agents/index.md) and [Verdict tokens and routes](../reference/verdicts.md).

## The fleet record and waiting

An item that cannot proceed carries one fleet comment, edited in place, that starts with a hidden
`fleet-record` marker. It lists the conditions the item waits on (another issue closing, a PR
merging) and why. The only way to wait is through one function that refuses a target in a repo
that is not enabled and refuses a cycle.

## Needs a person

There is no automatic retry. When the fleet cannot take a step, the item goes to `needs-human`
with the cause posted once. A choice that is the owner's by policy is posted as a decision: a
question, two to four options and a recommendation. A comment from the owner, or a push to the
PR's branch, runs the item again.

## Budgets

No loop runs without a budget. Every automatic dispatch of an agent on an item (a claim, a closure
check, a waiting re-check, a builder or rebaser re-dispatch on a PR) is an **attempt**, recorded in
the item's fleet record. The limit is `max_recheck_attempts` in `fleet-bounds.yml` (3). When it is
spent the dispatch is refused and the item goes to `needs-human` with one comment listing the
attempts. Progress resets the count: an owner comment, an owner edit or label change, a blocker
resolving, a merged PR naming the issue, or (on a PR) a new human push. A run that started and was
cut off is still charged; one that failed because of an environment fault the fleet detected is not.

A rebaser run that resolves a pull request's conflicts and pushes is progress, so it is not charged.
That loop has its own bound: after `[agents] max_consecutive_rebases` resolved rebases in a row (5),
the pull request goes to `waiting`, on the first pull request in the merge order or, with none to wait
on, on a re-check six hours later. It never goes to `needs-human` for this. A met wait or an owner's
comment or push starts the count again.

## The closer

After a PR merges, the **closer** checks the issue's own stated need against the repository's
current code. It is not a review of the diff. `CLOSE` closes the issue. `NOT_CLOSE` and
`UNVERIFIED` send it to `needs-human`. When it finds specific gaps it files them and the issue
returns to `ready`. Gaps that lie in another repo are filed there and the issue waits on them.

A closer that finds no defect and only pending items records a wait. When it is met the closer runs
again, unless code can settle it: its verdict verified every other item, every pending item says no more
than its condition checks ("CI is green") and that is read as met, and the default branch, the issue and
the owner's input are unchanged. Code then closes the issue through the closer's gates and says what it read
([ADR-0022](../architecture/adr-0022.md)).

A core-staleness issue (the `biffo` extension) is also closed by code, with no closer run, when the version
in `biffo.core.json` on the default branch is at least the `Newest tag:` release the issue names. The same
gates apply. The fleet tries this after a merge, when a wait clears, and before the closer on triage's
`LOOKS_DONE` and implementer `ALREADY_DONE`. An issue that names no release goes to the closer (ADR-0025).

A red-check issue (a non-required check red on a merged PR) is closed the same way, at the same four points,
when the named check's latest completed run on the default branch passed on a commit that includes every
merged PR referencing the issue. A name that is cut (`JS Dependency Audit (non-blocking,`) or matches more
than one check, an issue no merged PR references, and anything unread go to the closer (ADR-0026).

A green deploy or CI run also checks the open failure issues it may have cleared. It runs the closer on an issue
once, and again only when the issue or the owner's input has changed, a PR referencing it has merged, an item it
waited on has closed, or the issue is left in no state that anything else acts on. A run without a verdict does not
count, and a missing or unreadable record of the last check runs the closer.

## The verifier

Done-when items that can only be checked live (a deploy, a release, a running service) cannot be
checked from the code. The **verifier** runs after merge against the deployed state, using the
live-test credentials and a browser where configured, and writes a structured verification record
rather than a verdict token. The issue closes only once the live items are verified; a failed item
goes to `needs-human`, or to `waiting` while the thing it depends on is still to happen.

## Auto-merge: when it happens and when it refuses

A pull request is squash-merged automatically, and its branch deleted, when the prosecutor's
verdict is `SURVIVES`, or `SURVIVES-INCOMPLETE` once its remaining scope has been filed as a new
issue, or `UNVERIFIED` with `HIGH` confidence on a PR that references its issue (the issue's
post-merge step then checks what the prosecutor could not). Before merging the fleet re-reads the
PR's head and refuses unless it is still the commit the verdict was recorded against.

Issues filed from a review get one automatic round. What a review of such an issue's pull request files is
held until an owner replies `Approve` ([ADR-0021](../architecture/adr-0021.md)).

Everything held is listed in one issue, "Fleet held items", in the fleet repo (with no fleet repo, one per
repo). An owner approves several findings at once by replying there with their names, for example
`Approve owner/repo#1, owner/repo#2`.

It also reads every open code-scanning alert the PR introduces (the App needs "Code scanning alerts:
read"); a high or critical one sends the PR to the builder. Only GitHub's own answers that code
scanning is not set up (not enabled, Advanced Security or Code Security required, no analysis found)
mean there are none. After any other failed read, and on a repo that runs CodeQL while the head's
analysis is missing, unfinished or failed, the PR goes to `waiting` and is read again: when a check
suite on its head completes, and on a timer in case that event is missed. Past `retries.per_item`
failed timed re-reads it waits on a fleet-gap issue; it is never merged unread.

It refuses, and the PR goes to `needs-human`, when:

- the PR touches the bounds manifest, `CODEOWNERS` or the bounds guard (it needs the owner's
  sign-off, whatever the verdict; a missing code-owner review is that sign-off, so it is asked for once
  nothing else, such as a conflict, a failed required check, a branch behind its base or running CI,
  comes first), or the diff cannot be read to check;
- the verdict is `UNVERIFIED` with low or missing confidence, or the PR names no issue;
- a review is required, updating the branch from base failed, or the merge itself failed, including
  when GitHub still blocks it although every required check succeeded and nothing is pending.

Mechanical blockers are not refusals: a PR behind base is updated from it and waits for the new
checks (PRs ready at the same time merge one at a time), a failing check goes to the builder, a
conflict to the rebaser, and a check whose runner died is re-run.

## Concurrency

The poller reads events continuously but works at most `FLEET_MAX_CONCURRENCY` agents at once
(default 5); a full pool delays work, not the reading of events. A dependency install before an agent
starts takes one of the same slots. `FLEET_MAX_IN_PROGRESS_PER_REPO`
(default 3) caps the issues in `fleet-in-progress` per repo, so one busy repo cannot take every
slot. Each agent also has a wall-clock cap, 600 seconds by default and configurable per repo under
`[agents.timeouts]`. A prosecutor run that ends without a verdict is retried once, with up to 900 seconds;
a second one leaves the PR waiting on a fleet-gap issue. The closer of an epic whose milestones have closed is
handled the same way, and is not run again until an input changes: a new default-branch commit, an owner comment,
an edited body, or a closed milestone or blocker. An implementer or builder run that ends without a verdict keeps its
work, uncommitted changes included: the retry and the next dispatch continue from it and are told to. See
[Environment](../reference/environment.md).

## Cost

Agents run under the Claude Code login of the machine the poller runs on, so the cost is that
subscription's usage, not a per-call bill. What bounds it is the budget above (three automatic
attempts per item), the concurrency caps, the agent timeouts, and the rule that nothing retries on
its own once an item is at `needs-human`. Lower `FLEET_MAX_CONCURRENCY` to spend more slowly. A
billing or usage limit that blocks a CI runner is reported to `needs-human` rather than retried.

## Bounds

Every vocabulary the fleet can express (labels, markers, verdict tokens, event handlers, triggers,
environment switches, agent types, check primitives) is a finite list in `fleet-bounds.yml`. A
test fails on anything in the code that is not in the list. Growing a list needs a reviewed PR
and the owner's sign-off. Shrinking is free. See [Architecture](../architecture/index.md).

## Enabled repos, owners and the base branch

The fleet acts only on repositories in the enabled list, and only on comments from the
configured owner logins. Work is branched from and merged into the repo's default branch; the
`[branches] base` setting names the integration branch used when dispatching workflows and
cutting releases.
