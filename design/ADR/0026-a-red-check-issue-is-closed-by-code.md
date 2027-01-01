# ADR-0026: A red-check issue is closed by code

**Status:** Proposed 2026-12-31. Accepted when the owner merges the pull request that adds it.
**Date:** 2026-12-31
**Deciders:** Keiran Holloway (owner)

## Context

`consumer/merged_check.py` files an issue for a non-required check that was red on a merged PR.
Whether that check now passes is a fact GitHub can answer. The fleet paid for closer runs to read it
(#1548).

## Decision

The close-by-code step of ADR-0025, with the same gates and the same entry points, also closes a
red-check issue. All of these must be read and hold:

- the issue is open, and the fleet or an owner filed it;
- its marker and its title name the same check of that repo;
- the name is not cut: it does not end in a comma or an ellipsis and leaves no bracket open;
- at least one merged PR into the default branch references the issue (the fix);
- the latest completed run of that name on the default branch, looked for in its 20 newest commits,
  concluded `success`;
- that run's commit includes the merge commit of every such PR;
- no commit read has two check runs of that name, and the passing job belongs to the workflow the
  issue recorded, when it recorded one.

Anything else leaves the issue to go on as before, so the closer judges it. The fleet keeps filing
GitHub's name unshortened: a name that GitHub itself cuts (an unquoted `#` in a workflow's job name)
cannot be recovered.

## Consequences

A settled red-check issue costs no closer run. A check that went green with no referencing PR, that
runs only on pull requests, or that is reported as a commit status still goes to the closer.
