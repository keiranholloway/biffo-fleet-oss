# ADR-0022: A met closer wait is settled by code when nothing else has changed

**Status:** Proposed 2026-12-31. Accepted when the owner merges the pull request that adds it.
**Date:** 2026-12-31
**Deciders:** Keiran Holloway (owner)

## Context

A closer that finds no defect, only items still pending, records a wait. When the wait was met the
fleet always ran the closer again, although it often had nothing new to judge: the code, the issue
and the owner's input were as before, and the pending items were facts GitHub could answer (#1548,
milestone 5).

## Decision

After a pending verdict the fleet stores in the item's existing `fleet-record` (field `closer_check`,
no new marker) the commit the closer checked, a digest of the issue's and owner's text, the verified
items, each pending item with its condition, and a digest of the verdict comment. Nothing is stored
when an item is neither verified nor pending on an `item(...)` or `check(...)` condition, or when the
verdict names a gap, a blocker, a missing capability or work elsewhere.

Nothing is stored either when the verification record has a `[fail]`, or an unmet entry that is not
one of the pending items. An `[unverifiable]` or `[unjudgeable]` entry for a pending item is not
counted: its condition is read before the close. This matters in the fleet's own repo, where
self-verification marks "CI on `main` is green for the merge commit" as `[unjudgeable]`.

When the wait is met, code closes the issue only when all of these are read and hold:

- the verdict comment is still the latest comment on the issue, apart from the fleet record;
- the fleet or an owner filed the issue, and its text and the owner's input are unchanged;
- the default branch is still at the checked commit;
- every pending item is met: an issue closed as completed, a PR merged, or a passing check, and
  none of them names a live observation;
- an item that names a branch or the merge commit ("CI on `main` is green for the merge commit")
  has a `workflow_succeeded` condition on the issue's repo, at the merge commit of the one merged PR
  into the default branch that references the issue. The branch and the PR are read then; none or
  several such PRs sends it to the closer;
- `live_instance_gate()`, `owner_blocks_close()` and `unanswered_owner_scope()` all allow the close.

Anything else, including an older record without these facts and a failed read, runs the closer or
verifier as before. The closing comment says what was read.

## Consequences

Some met waits cost no closer run. A comment from anyone after the verdict, or any merge to the
default branch, sends the item to the closer even when it is irrelevant: the safe direction.
The first closer check after a fix merges is unchanged.
