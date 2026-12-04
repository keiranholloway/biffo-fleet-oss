# Consumer

Long-polls the SQS queue `webhook/` forwards into, verifies each message's GitHub
signature, and dispatches `pull_request` `opened`/`synchronize` events to the prosecutor
(the prosecutor agent → `bin/extract_verdict.py`, both already built and proven — this
module only orchestrates them). Posts the verdict as a PR comment. An outbound-only
process: it calls out to SQS, nothing calls in to it.

Split into three pieces, each independently tested (`python3 -m unittest discover` from
the repo root — a hardcoded count here goes stale the moment a test is added, which is
exactly what happened to the number this line used to have). No real AWS/GitHub calls needed to run them:

- `signature.py` — HMAC verification, the one thing standing between "anyone who finds
  the queue" and "real work gets triggered"
- `dispatch.py` — checkout the PR, run the prosecutor, extract the verdict, comment
- `poll.py` — the long-poll loop and message routing (thin; calls the above)

## Running it

The event source is chosen by `[events] source` (`event_source.py`): `sqs`, the default described
here, or `delivery-log`, which needs no AWS (see `docs/operating/running.md`).

Needs `QUEUE_URL` and `GITHUB_WEBHOOK_SECRET` in the environment, and `gh`/`git`/`claude`
on `PATH` with the same subscription login this workstation already uses.

For a one-off manual run:

```sh
QUEUE_URL=https://sqs.eu-west-1.amazonaws.com/<account-id>/biffo-fleet-prosecutor-events \
GITHUB_WEBHOOK_SECRET="$(cat ~/.config/biffo-fleet-webhook-secret)" \
python3 consumer/poll.py
```

For a real, restart-on-failure, survives-a-reboot deployment, run `consumer/poll.py` under a
process supervisor (e.g. a systemd user unit) with the same environment, kept out of git: a
credential has no business in the repository.

## Operator config

Every estate-specific value (App ID, slug, bot user ID, key path, owner logins, fleet and template
repos, Lambda and log-group names, enabled repos, per-repo timeouts, heavy-hook repos, credential
file maps, the `dev` base-branch convention, state/cache/work paths) is read from a TOML file:
`$BIFFO_FLEET_CONFIG`, default `~/.config/biffo-fleet/config.toml`. `config.example.toml` documents
every key with neutral values. Installations are discovered through `GET /app/installations`
(cached) unless an `[installations]` table is given. The hermetic harness points
`BIFFO_FLEET_CONFIG` at `consumer/fixtures/test-estate-config.toml`.

## Configuring the GitHub side

`biffo-fleet` → Settings → Webhooks → Add webhook:

- Payload URL: your ingress endpoint, `https://<api-id>.execute-api.<region>.amazonaws.com` (`[aws] ingress_url` in the operator config)
- Content type: `application/json`
- Secret: the same value as `~/.config/biffo-fleet-webhook-secret`
- Events: "Let me select individual events" → Pull requests only

## What isn't built yet

Merge decisions (step 6 of the build sequence) — right now every prosecution just posts a
comment with the verdict, nothing merges or blocks automatically. A dead-letter queue for
messages that fail processing (currently: log the error, delete anyway, no retry).

## Self-deploy

The unit runs from `~/.local/share/biffo-fleet/deploy`, a `current` symlink to a release
directory `~/.local/share/biffo-fleet/deploy.releases/<sha>` (a `git worktree` per commit; never
edited by hand). On a merged `pull_request` into `example-owner/biffo-fleet`'s default branch,
`self_deploy.py` fetches, prepares the new commit in a release directory of its own, syncs the
dependencies in `pyproject.toml` if it changed, and runs the unit suite and the startup preflight
there. The running poller's directory is never modified. Red: discard the new directory and file a
fleet issue. Green: the release is pending (`pending-deploy.json`, `pending_since`, and the log) until
no agent is running or `[self_deploy] restart_window_minutes` (default 60, `0` = at once) has passed
since the first waiting merge. Then the poller starts no new agents, drains in-flight workers, and exits;
`Restart=always` restarts it, and `bin/start_guard.py` (`ExecStartPre`) switches `current`
atomically to the new directory. Three starts that never reach "listening" switch `current` back to
the last good directory. The two newest releases are kept. Startup logs
`poll: listening on … at <sha>` and the heartbeat file's second line holds the deployed sha.

### Migrating an existing install (once, operator)

The unit's `WorkingDirectory` and start-guard drop-in keep pointing at
`~/.local/share/biffo-fleet/deploy`; that path becomes the symlink, so no unit line changes.
Until this is done self-deploy logs "not migrated" and does not deploy.

```
systemctl --user stop biffo-fleet-poller      # the unit name on the host
cd ~/.local/share/biffo-fleet
sha=$(git -C deploy rev-parse HEAD)
mkdir -p deploy.releases
mv deploy deploy.releases/$sha
ln -s deploy.releases/$sha deploy
systemctl --user start biffo-fleet-poller
```

The moved clone stays as a release (its `.git` holds the worktrees' objects) and is never pruned.

## Hermetic tests

Run the suite with `scripts/test.sh` (= `python3 -m consumer._testing discover`), not bare
`unittest discover`. It sets a temp `HOME`, invalid `GH_TOKEN`, temp `FLEET_*_PATH/DIR`, dummy AWS
creds with an unreachable endpoint, and shims `gh` / `git push` to exit 97
("unmocked gh call in tests"). Self-deploy uses it; agents should too.

Bare `python3 -m unittest` from the repo root (`consumer.test_x`) is also made hermetic by a hook
in `consumer/__init__.py`, but that hook only runs when the `consumer` package is imported. It does
**not** engage when unittest is launched from inside `consumer/` (`cd consumer && python3 -m
unittest test_x`), because the test module is then imported as a top-level module: `HOME` stays
real and `gh` / `git push` are not shimmed. Always run from the repo root or use `scripts/test.sh`.
