# Working with the fleet

## File an issue

Write the issue as a specification: what you want, how you will know it is done, and any file or
behaviour it must touch. Triage reads the issue as written. Items that are ambiguous go to
`needs-human` with the question.

- **Done-when** items that can only be checked live (a deploy, a release) are verified after
  merge by the verifier before the issue closes.
- **Epics**: an issue that tracks several pieces of work is an epic (triage detects a tracker, or
  carry the `epic` label). The planner proposes milestones and posts them for approval; reply
  **Approved** and the fleet files each milestone as an issue and waits on them. In a milestone,
  a `Depends-on:` line makes it wait for an earlier milestone.
- **Owner-only items**: an issue only you can carry out says, in one paragraph, that there is no code
  to build and `do not dispatch an implementer` (for example `This is an owner action with no code
  to build, so do not dispatch an implementer.`). The fleet never builds it. While an item it depends on is open
  (a `Depends-on: #N` line, or a plan's dependency) it is `waiting`. Once they have all closed it goes to
  `needs-human` with a checklist worked out from what merged: the first line says what you need to do, then numbered
  steps and the check. Record the result in a comment and the closer checks it and closes the issue, or close it
  yourself.
- An issue that points at another with `Part of #N` or a referenced spec is built against that
  spec's text.

## What you see

1. A `ready` label once triage accepts it.
2. `fleet-in-progress` while an implementer works; then a pull request that references the issue.
3. A prosecutor verdict comment on the PR. `BROKEN` or `INERT` sends it to the builder;
   `SURVIVES` lets it merge.
4. After merge, the issue is verified and closed with `closed-by-fleet`, or goes to `waiting`.

## When it asks you something

`needs-human` means the fleet stopped. Read its last comment: either a decision (pick an option by
replying), or a failure with its cause. Reply on the issue to resume. Removing the label does not
help on its own; a comment from an owner login or a push to the PR branch is the trigger.

## Re-running a step with a comment

There is no retry button. To run an item again, comment on the issue as an owner login, or push to
the PR's branch. Either counts as progress: it resets the item's attempt budget and the fleet picks
the item up from where it stopped. Use the comment to say what was wrong or what changed, because
the next agent reads it. For example, after the fleet stops on a failure, reply with the missing
information or the fix and the same step runs again. If you want a decision, reply with the option
you choose. Comments from anyone who is not an owner login are ignored.

## Budgets, auto-merge and refusals

An item gets three automatic attempts before the fleet stops and asks you. A pull request is merged
automatically when the prosecutor's verdict is `SURVIVES` (or `UNVERIFIED` with high confidence and
a linked issue). One that touches the bounds manifest, `CODEOWNERS` or the bounds guard goes to you
as a decision, and is merged only after you approve it: submit an approving review on its current
head. The fleet picks the approval up within 15 minutes; an approval of an earlier head, or by anyone
who is not an owner login, does not count. After merge the closer checks the need was met
and the verifier checks the live done-when items. See [Concepts](../concepts/index.md) for the full
rules, and for concurrency and cost.

## Bounds changes

If an agent needs something outside the bounded vocabularies it reports
`BOUNDS_EXTENSION_NEEDED` and the item becomes a decision. The fleet never grows its own bounds.

## Safe by default

Agents run with a deny-list of mutating commands and can only affect the repo through the
deterministic steps. They run unconfined on the host, though: see the
[Security model](../security/index.md).
