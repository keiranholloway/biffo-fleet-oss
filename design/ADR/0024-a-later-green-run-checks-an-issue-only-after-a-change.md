# ADR-0024: A later green run checks an issue only after a change

**Status:** Proposed 2026-12-31. Accepted when the owner merges the pull request that adds it.
**Date:** 2026-12-31
**Deciders:** Keiran Holloway (owner)
**Concerns:** #1548, #1563.

## Context

Every successful deploy or `CI` run ran the closer on each matching open `deploy-failure` issue, although often
nothing it judges had changed since the run before.

## Decision

The closer runs once on such an issue for a given issue text and owner input. A later success runs it again only when:

- the issue's title or body, or the owner's input, has changed;
- a PR that references the issue has merged since;
- an item the issue was waiting on has closed since;
- the issue no longer carries a state in which something else will look at it (`ready`, `fleet-in-progress`,
  `waiting`, `needs-human`).

A run does not count when it reached no verdict, when a close or label write of it failed, or when it left the issue
in none of those states. What was last checked is one file per issue under the state dir (`later-green/`), so it
survives a restart. A missing or unreadable file, or a fact that cannot be read, runs the closer. The owner's own
comments being unreadable leaves the delivery for redelivery, as for any agent run.

## Consequences

- A cause that only time or a later green run clears is judged on the first success. A later success on an
  unchanged issue adds nothing; the issue's wait or the owner is what moves it on.
- Each success costs a few GitHub reads per open issue instead of a closer run.
