# ADR-0023: No closer run starts because an issue was opened

**Status:** Proposed 2026-12-31. Accepted when the owner merges the pull request that adds it.
**Date:** 2026-12-31
**Deciders:** Keiran Holloway (owner)
**Concerns:** #1548, #1558.

## Context

A newly opened issue got a quiet closer run ("is this already done?") and then, unless it closed, a triage run.
Triage asks the same question: its `LOOKS_DONE` verdict hands what it found to the closer. On 2026-12-31, to about
15:00 UTC, the check on new issues ran 132 times, cost $30, and closed 5 issues.

## Decision

- An opened issue goes to triage. No closer runs before it. An issue that is already done is found by triage and
  closed by the closer, which verifies it independently (`LOOKS_DONE`).
- An owner-only item keeps its quiet closer check (`owner_only.hold()`): triage holds it without running the triage
  agent, so nothing else would notice that the owner has done it.
- The resume step `intake` in a wait record now means triage. An owner-only item's check still happens, because
  triage reaches it. Records written for a newly opened issue drop the closer's count and go to triage.

## Consequences

- An ordinary issue that is already done costs a triage run and then a closer run, instead of one closer run.
- An issue that is not done costs one run fewer.
- `LOOKS_DONE` runs the full closer, so an unconfirmed one may wait, verify live or re-queue, where the quiet check
  left the issue untouched.
