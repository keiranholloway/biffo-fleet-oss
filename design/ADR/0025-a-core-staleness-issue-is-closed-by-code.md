# ADR-0025: A core-staleness issue is closed by code

**Status:** Proposed 2026-12-31. Accepted when the owner merges the pull request that adds it.
**Date:** 2026-12-31
**Deciders:** Keiran Holloway (owner)

## Context

Whether a core-staleness issue is done is a fact GitHub can answer: the version in `biffo.core.json`
on the default branch. The fleet paid for closer runs to read it (#1548, milestone 3).

## Decision

One "close by code" step (`consumer/close_by_code.py`) does every close the closer did not judge. It
applies `live_instance_gate()`, `owner_blocks_close()` and `unanswered_owner_scope()` (a gate that
cannot be read blocks), posts what was read, and closes through the `CLOSED` transition. It serves the
met wait of ADR-0022 and any issue whose condition an extension can read (the `close_condition` hook).

A core-staleness issue's condition is met when all of these are read and hold:

- the issue is open, and the fleet or an owner filed it;
- its body names the newest release as ``Newest tag: `core-vX.Y.Z` `` (the template's workflow);
- the version in `biffo.core.json` on the default branch is at least every `core-v` release the body
  names.

The step runs after a merge (before any deploy wait, verifier or closer), when a wait clears, and
before the closer on triage's `LOOKS_DONE` and implementer `ALREADY_DONE`. Otherwise the issue goes on
as before. An issue the fleet files itself (`STALENESS_BODY`) names no release, so it goes to the closer.

## Consequences

A settled core-staleness issue costs no closer run. A release published after the issue was filed does
not keep it open: a later staleness issue covers it. A wait that clears costs one more issue read.
