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

An issue that is clear but too large for one run is split into two to six issues, which the fleet works in order. The
original waits for them, then is checked against its own done-when. A part is not split again.

## Label-only intake

An install can name one intake label ([how to set it](../operating/install.md#label-only-intake)). With
no label set, nothing in this section applies. With one set, an issue without it is never triaged,
claimed, commented on, relabelled or closed by the fleet, whatever other labels it has (`ready`,
`waiting`, `needs-human` and `epic` included). Label names compare without regard to case.

### What triggers an issue

- **Opened with the label** by a trusted author: a fleet login, a GitHub App bot or someone with write
  access.
- **Given the label later** by a person with write access, whoever wrote the issue. A label added by
  anyone else, or by a bot, triggers nothing; that includes an issue template that applies it for someone
  without write access.

`ready` on its own starts nothing. An issue is triaged once: adding the label to one that is closed or
already has a fleet state does not triage it again. Issues the fleet files itself in an enabled repo
carry the label, so epics and follow-ups complete.

### Pull requests and failed runs

The fleet works a pull request only if **the fleet opened it or it carries the label**. Any other is
never reviewed, pushed to, rebased, commented on, labelled or merged, its merge closes and files nothing,
and it holds up nobody in the merge order. Pull requests from forks are ignored even with the label.
Adding the label to a pull request that is already open starts nothing by itself, but any later fleet
pass or event that reaches the pull request may act on it. A push to the default branch can make the fleet
rebase it, if it conflicts, and push the result to its branch; a push to its branch or a comment on it from
an owner login can get it reviewed.

A failed CI or deploy run is diagnosed and filed only when its commit came from a pull request the fleet
handles, so a failure from a person's unlabelled pull request, or from a commit pushed with no pull
request, starts no agent and files no issue.

### Limits

- One label for the whole install; there are no per-repo labels.
- No backfill: an issue that already had the label before the install, or before you turned the setting
  on, is not picked up. Remove the label and add it again. One that already has a fleet state and the
  label carries on from that state.
- Removing the label stops new work on an issue. It does not stop an agent that is already running.
- The label is an intake filter, not a security boundary: anyone who can add it can start work
  ([Security model](../security/index.md#the-intake-label)).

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

A pull request whose review requests changes is not merged: the builder is sent the review's text to
rework it, within the same attempt budget. If that does not clear it, you are asked to resolve the
review. A pull request whose required review has not arrived yet waits for it, and is merged once it is
approved (the reviews are read again at each check pass). If no approval arrives on its head within
30 minutes (`[pr.review_wait_minutes]`, per repo; `0` where no reviewer is expected), or the head is
approved and GitHub still requires a review, it comes to you to approve, as a bounds sign-off does; if
changes are requested after that, the fleet picks it up within 15 minutes. A push that did not come from that
rework (a base update, a CI fix, a rebase) does not clear the request: the builder is still sent its
text. Once the builder has been sent and the request is on an older commit than the head, the pull
request waits for the reviewer to look again, and after 24 hours you are asked to resolve the review.

## Bounds changes

If an agent needs something outside the bounded vocabularies it reports
`BOUNDS_EXTENSION_NEEDED` and the item becomes a decision. The fleet never grows its own bounds.

## Safe by default

Agents run with a deny-list of mutating commands and can only affect the repo through the
deterministic steps. They run unconfined on the host, though: see the
[Security model](../security/index.md).
