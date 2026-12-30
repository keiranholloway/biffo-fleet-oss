---
name: onboard_repo
description: Onboard a new GitHub repo onto biffo-fleet -- allow-list, webhook, canonical labels, dead-label cleanup, live proof. Use when asked to onboard, add, or wire up a repo to the fleet.
---

Two real gaps were found when a repo was onboarded by hand: the canonical label set was
never created (triage's own label-add silently failed), and the repo carried 13 dead
old-fleet label definitions nothing will ever apply or remove again. This skill exists so
neither gap recurs on the next repo.

Takes one argument: `owner/repo` (e.g. `<owner>/<repo>`). Run every
step below in order; do not skip the verification steps to save time -- each one exists
because an earlier onboarding silently half-worked without it.

## 0. Prerequisites

- The repo's owner must already be covered by the App installation or the operator's
  config (`[installations]`, `[credentials.*]` -- see `config.example.toml`). If the owner
  isn't there, onboarding a single repo isn't enough -- stop and raise that first (a new
  installation or credential file, plus `[credentials.cloudwatch_readonly]` if the repo's
  issues will ever reference live AWS evidence).
- Confirm the interactively logged-in `gh` session (not any `GH_TOKEN`-scoped call) has
  **admin** on the target repo -- creating a webhook needs it, and the bot identity
  historically only has push/write (see `webhook/README.md`):

  ```
  gh api repos/<owner>/<repo> --jq .permissions.admin
  ```

  If this isn't `true`, stop -- do not attempt the webhook with a lesser token.

**The App installation must include this repo, not just its owner.** An installation with
`repository_selection: selected` does not pick up a new repo. Print each installation's
selection mode and settings page:

```
cd <fleet checkout>
python3 -c "
from consumer import gh_app
for i in gh_app._api_list('/app/installations', gh_app.mint_jwt()):
    print(i['account']['login'], i['repository_selection'], i['html_url'])
"
```

If the owner's installation says `selected`, the **owner** adds the repo on that settings
page (Repository access). The API refuses this to a user token (403), so it cannot be
scripted here. Then, whatever the mode, check that the repo appears in the installation's
`GET /installation/repositories`:

```
cd <fleet checkout>
python3 -c "
from consumer.onboard import app_sees
print(app_sees('<owner>/<repo>'))
"
```

This must print `True`. If it does not, stop and ask the owner to add the repo -- do not
allow-list it or carry on to the later steps.

## 1. Allow-list the repo

Add `owner/repo` to the allow-list the operator's config names (`[repos] enabled` or
`enabled_file`; `enabled-repos.txt` when neither is set), grouped under its owner's block.
`consumer/repos.py` refuses to dispatch anything for a repo not listed here, regardless
of what a webhook delivers -- this is the actual authority, the webhook is necessary but
not sufficient on its own.

## 2. Create the webhook, subscribed to the FULL current event set

Read the live secret and shared endpoint rather than hardcoding either here (they can
rotate; the operator's config, `[aws] ingress_url`, holds the endpoint). **Check `route_message()`
in `consumer/poll.py` first for the current, authoritative list of handled event
types** -- this skill's own list below is a snapshot and will go stale the next time a new
event type ships (`workflow_run` and `check_suite` both were added after several
repos had already been onboarded with fewer events -- don't repeat that):

```
SECRET=$(cat <webhook-secret-file>)
gh api repos/<owner>/<repo>/hooks -X POST \
  -f name=web \
  -F active=true \
  -f 'events[]=issues' \
  -f 'events[]=pull_request' \
  -f 'events[]=workflow_run' \
  -f 'events[]=check_suite' \
  -f 'events[]=issue_comment' \
  -f 'events[]=push' \
  -f 'config[url]=<[aws] ingress_url from the operator config>' \
  -f 'config[content_type]=json' \
  -f "config[secret]=$SECRET"
```

`issues` + `pull_request` both, not `pull_request` alone -- confirmed live against
the template repo's working hook; `webhook/README.md` said `pull_request`-only at the
time and was stale.

**Whenever a NEW event type is added to `route_message()`**, that code change is itself
the trigger to backfill every ALREADY-onboarded repo's webhook with the new event (a
one-time `gh api .../hooks/{id} -X PATCH -f 'add_events[]=...'` per repo, which adds to its
existing events; PATCHing `events[]` instead replaces the whole list) -- do this then, not via a periodic audit later. Update this
skill's own event list in the same change, so every future onboarding gets the new event
automatically and never needs a backfill at all.

## 3. Verify the webhook actually reaches the pipeline

Do not trust the hook creation response or even a 202 alone -- prove the full chain:

```
gh api repos/<owner>/<repo>/hooks/<id>/pings -X POST
sleep 2
gh api repos/<owner>/<repo>/hooks/<id>/deliveries --jq '.[0] | {event, status, status_code}'
```

`status_code` must be `202`. Then confirm it actually reached the workstation consumer,
not just API Gateway:

```
tail -5 <consumer-log>
```

Expect a line like `poll: delivery <id> -- event type 'ping' not handled, ignoring` --
that exact message is success (a ping is deliberately not a handled event type; seeing it
land and get correctly ignored proves the wiring).

## 4. Create the canonical label set

Do not hand-maintain a static list in this skill -- derive it live from the code that
actually reads/writes these labels, the same "single source of truth" discipline this
whole pipeline follows everywhere else:

```
cd <fleet checkout>
python3 -c "
from consumer.labels import CANONICAL_LABELS, CANONICAL_LABEL_PREFIXES
names = sorted(l for l in CANONICAL_LABELS if not any(l.startswith(p) for p in CANONICAL_LABEL_PREFIXES))
for n in names:
    print(n)
"
```

(`depends-on:` prefixed labels are excluded on purpose -- those are per-issue dynamic,
never pre-created, and `dependency_sweep.py` owns their lifecycle, not onboarding.)

Diff that list against the target repo's existing labels
(`gh label list --repo <owner>/<repo> --json name`). For each missing one, pull its exact
color/description from the template repo (`[repos] template` in the operator's config; the
reference repo, expected to carry the full set) via `gh api repos/<template-repo>/labels/<name>`, then create it in the
target repo with the same values. **If a name is missing even on the template repo** (found
live: a real, used label that had simply never fired there yet) -- read the label's own definition/usage comment in
`consumer/decide.py` or `consumer/issue_state.py` to write a real description, create it on
BOTH the reference repo and the target, and don't treat the absence as "this label doesn't
really exist."

Some names (`epic`, `parked`, `in-progress` under its old-fleet meaning) may already exist
on a repo that predates biffo-fleet -- from old-fleet's own categoriser. `gh label
create` fails loudly on a name collision; skip creating any name already present rather
than erroring the whole run.

**Whenever a NEW canonical label is added to `consumer/decide.py` or
`consumer/issue_state.py`** (e.g. `checks-failed`, added by #5/#11), that code change is
itself the trigger to backfill the label onto every ALREADY-onboarded repo, the same
"backfill now, not via periodic audit" discipline Step 2 already applies to webhook event
types -- a label can ship in code but never be created anywhere, including the template repo itself. `set_hold_label()`/
`set_issue_state()` build one combined `gh ... --add-label X --remove-label Y` call; when
`X` doesn't exist yet, the remove half can silently succeed while the add half fails,
leaving a PR or issue with NO label at all and invisible to triage/sweep -- worse than the
state before the call, not just a no-op. Backfilling immediately when a label is added
closes this before it can recur; do not wait for the next full onboarding to catch it.

## 5. Audit and strip dead old-fleet label vocabulary

A repo old-fleet already touched carries its own taxonomy: `fleet:queued`,
`fleet:prosecuting`, `fleet:rejected`, `fleet:advocated`, `fleet:hold`, `fleet:blocked`,
`needs-decision`, `needs:placement`, `lane:in-repo`, `lane:new-plugin`, `lane:new-sibling`,
`lane:fleet-mechanics`, and bare `in-progress` (old-fleet's own claim-lease marker --
NOT the same as biffo-fleet's own `fleet-in-progress`, deliberately named to avoid
collision, see `consumer/issue_state.py`'s own comment on `STATE_IN_PROGRESS`). Old-fleet's
Foreman is intentionally off and its cron automation was removed -- nothing will ever apply or clear these labels again.

Before deleting any of them, check they carry zero risk to currently-open work:

```
for l in "fleet:queued" "fleet:prosecuting" "fleet:rejected" "fleet:advocated" \
         "fleet:hold" "fleet:blocked" "needs-decision" "needs:placement" \
         "lane:in-repo" "lane:new-plugin" "lane:new-sibling" "lane:fleet-mechanics" \
         "in-progress"; do
  gh issue list --repo <owner>/<repo> --label "$l" --state open --json number --jq 'length'
done
```

Any label with `0` open issues is safe to delete outright (`gh label delete "<name>"
--repo <owner>/<repo> --yes`) -- consistent with ADR-0019's own principle that labels are
a derived, disposable cache, never a system of record, so removing one from already-closed
issue history costs nothing actionable. `in-progress` specifically carries a documented
caveat in `consumer/issue_state.py` ("paused now, but not guaranteed to stay paused") --
even at zero open usage, name this one explicitly and ask before deleting rather than
silently including it with the rest.

If any candidate label DOES have open-issue usage, stop and ask -- do not delete
something an open issue currently relies on for visibility, even if it reads as stale.

Do not touch `bug`, `enhancement`, `feature:*`, `platform`, `product`, `class:*`,
`priority:p1-p4`, `recurrence`, `stopgap`, or any other clearly product/repo-specific
label -- confirmed via `grep` that biffo-fleet's own code never reads any of these;
they're the repo's own taxonomy, not fleet vocabulary, and onboarding has no business
touching them.

## 6. Commit

Stage and commit `enabled-repos.txt` (and `webhook/README.md` if its own "Configured"
repo list needed updating). One commit, naming the repo and citing this skill's own
verification steps in the message body, matching this session's own commit style.

## 7. Retroactive catch-up: secretly-done sweep, THEN full triage -- required, not optional

Triage only fires automatically on a genuine `issues.opened` webhook -- deliberately no
retroactive sweep rides that same trigger, so nothing pre-existing gets auto-triaged
just by virtue of the repo becoming enabled. But onboarding a repo and then leaving its
existing backlog completely unexamined defeats half the point -- an issue can sit at `needs-human` for days before onboarding
even happens, purely because nothing had ever checked whether it was actually still a
real problem. The owner's own framing: "kind of defeats the purpose if we don't try to
close what is in there" -- and, once asked directly, confirmed this should be full
triage, not just the closure check: "yes, always full triage."

**Step 7 -- full triage on everything that's still open.** For every open issue, run `check_ready_for_triage()` (the real triage agent -- `READY`/`NOT_READY`/
`EPIC`/`CROSS_REPO`), not just the closure check. This is a deliberate, confirmed
behaviour: it WILL label `ready` and let the normal pipeline dispatch an implementer
against real pre-existing work, not just verify closure. Proven valuable live on
an issue: old-fleet's own categoriser had labelled it `needs-decision`, but
it was actually well-specified (clear repro, clear recovery command, clear completion
criterion) -- triage correctly found it `READY`, something the closure-only check would
never have surfaced.

```python
import sys, json
sys.path.insert(0, "<fleet checkout>")
from consumer.triage import check_ready_for_triage
data = json.load(open("<scratch path with title/body from gh issue view --json title,body>"))
outcome = check_ready_for_triage("<owner>/<repo>", <issue_number>, data["title"], data["body"], "<default_branch>")
print("OUTCOME:", outcome)
```

Run both steps in the background (`run_in_background` or `nohup ... &`, not a
foreground 60-120s call) -- each issue needs a real checkout + agent dispatch, so a
repo with several open issues can take several minutes per step. Report every outcome
honestly -- a `NOT_READY` on real open work is the ordinary, expected outcome, not a
failure of this step.

Both steps only cover issues eligible in the first place (the `SKIP_LABELS`/
`depends-on:` exclusions) -- anything excluded (already carrying a real cross-repo
`depends-on:`) stays
exactly as it was, for a human or a later dispatch to handle. After step 7 relabels an
issue with real biffo-fleet vocabulary, its old dead-old-fleet labels
(`needs-decision`, etc.) may drop to zero open usage and become safe to strip under
step 5's own rule -- re-check before deleting, don't assume.
