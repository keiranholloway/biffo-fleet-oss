---
name: clear-blocked
description: Owner walkthrough of everything that depends on a human, root-first. Measures the stalled roots (fleet-dashboard frozen block) and every open needs-human item from code, checks each repo's base branch, groups by cause ranked by items released, re-checks every item live, and classifies it as decision, capability or stale. Use when the user says "/clear-blocked", "what's blocked", "clear the blockers", or wants the periodic review of what the fleet has parked for a human. Never merges, publishes, deploys or pushes code.
---

Owner-initiated walkthrough. Order work by how many items each action releases, not by repo order.

## Vocabulary: import it, never hardcode it

States are the four (`ready`, `fleet-in-progress`, `waiting`, `needs-human`). There are no
`depends-on:` labels and no PR hold labels.

Import check (must run clean; a failure means this skill is stale, so read the module first):

```
python3 -c "import sys; sys.path.insert(0, '<fleet checkout>'); from consumer.issue_state import STATE_NEEDS_HUMAN, STATE_WAITING; from consumer.deploy_watch import DEPLOY_FAILURE_LABEL; from consumer import waiting; from consumer.repos import load_enabled_repos"
```

A wait is a `fleet-record` comment: `waiting.find_record(Item)`, `waiting.open_waits(Item)`.

## 1. Measure from code, never by hand

- **Input A, stalled roots.** The fleet-dashboard's published `frozen` block, computed by
  fleet-dashboard's `collect.py`:
  `jq .frozen.roots` over the dashboard's published `metrics.json`.
  Each root has its frozen count, reasons and side.
- **Input B, human-parked items.** Every open `needs-human` issue and PR across
  `sorted(consumer.repos.load_enabled_repos())`. One `gh issue list` / `gh pr list` call per
  repo, filtered locally on labels (the API budget is shared with the fleet).
- Walk the union of A and B. Do not count by hand; if the numbers look wrong, fix the source.

## 2. Check the base branch first

For each repo with stalled PRs, check whether the default branch's required checks are green
(`gh run list --repo <r> --branch <default> --json conclusion,workflowName,createdAt`, newest per
workflow). One red base branch blocks every PR in the repo and does not appear as a root. If red,
that is the top cluster: surface the failing check and its cause before anything else.

## 3. Group by cause, rank by items released

Present one table before asking anything: cause, side, repos, items frozen (or parked), class,
proposed action. Order clusters by frozen count, largest first. Report the split, e.g.
"N parked: D decisions, C capability, S stale".

## 4. Re-check every item live, then classify

A label is a disposable cache. Never present an item on its label alone. Read the fleet's own
last comment or `fleet-record` for the stated reason, then compare it with current state
(`gh pr view --json mergeable,mergeStateStatus,statusCheckRollup`; trust `mergeStateStatus` over
`statusCheckRollup`). For a `waiting` item, chain to the thing it waits on until you reach the
root that is actually blocked.

### Decision
A choice only the owner can make, using the fleet's own options.
- Reply with exactly `Option: <title>` on the first line, then evidence.
- Before recommending an option, check its `Observable result` line:
  - none, or it names an unrelated item: the fleet will park it again. Say so and prefer
    an option with an observable result the fleet can see.
  - a bare `Approved` approves a `needs-human` PR; use it only when that is intended.
- Ask one decision at a time with named options, recommended first.

### Capability
The fleet cannot do it: a credential, a dev check, a fixture, a GitHub setting.
- Add the class to the register (fleet-dashboard `annotations.yml` `class_register`) instead of
  filing one issue per item.
- If a one-off human action unblocks the class, ask once per batch (multiSelect), not per item.

### Stale
Already resolved: a later deploy contains the commit, CI has been green since, or the target is
closed. List the batch with the evidence for each; after the owner OKs the batch, close each
with its evidence. Also `deploy-failure` items whose tracked branch's later deploy run succeeded.

## 5. Dev checks: one batch, approved once

Present all dev checks together and get one approval for the batch.
- Persona credentials: the secret-store path or credential file named in the operator's config
  (`[credentials.live_test]`), or the app's persona switcher in the browser.
- Role-gated surfaces: name the role each one needs (for example `admin`, `founder`) in the batch.
- Post evidence that says what was and was not checked (API only vs rendered UI).
- Paid steps (LLM runs) need explicit owner approval, one each. A batch approval does not cover them.

## 6. Write rules

- Text from an owner login (`[owners]` in the operator's config) is a fleet instruction. Keep replies to the option line plus evidence.
- Full URLs in bodies, never `#N` shorthand.
- Post through REST (`gh api`), and check the comment is not already there before posting:
  GraphQL writes from an owner account have returned 500s, and a retry can double-post.

## 7. Record

- One line per intervention in fleet-dashboard `annotations.yml` `interventions` (once that key exists).
- After the next cron run, re-read the dashboard's `.frozen` count and report the items released.

## Absolutes

- Never merge a PR, publish a package, deploy, or push a code change, whatever the owner picks.
  Say plainly that it is the owner's or the pipeline's action.
- Never act on an answer the owner did not give. A recommendation is not a resolution.
- Never trust a label without re-checking it live.
- Never push an item through by hand (body edits plus `ready`, hand-applied triggers).
