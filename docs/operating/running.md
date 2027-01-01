# Running and upgrading

## Event sources

`[events] source` in `config.toml` selects where the poller gets GitHub events from.

| Source | Needs | How a delivery is trusted |
|---|---|---|
| `sqs` (default) | The AWS ingress, AWS credentials, `QUEUE_URL`, `GITHUB_WEBHOOK_SECRET` | Its HMAC signature, verified with the App's webhook secret. |
| `delivery-log` | Only the App key. No AWS account, `boto3` is never imported | It was fetched from GitHub's API with the App's own credentials. |

An install with a queue URL and no `[events]` table keeps using SQS.

### Running without AWS

`biffo-fleet setup` does this by default ([Installing](install.md)). By hand:

1. Create the App with a webhook URL, because GitHub only logs deliveries for an App that has an
   active webhook. The URL need not answer: pass `--webhook-url https://192.0.2.1/webhook` (a
   reserved documentation address) to `init`. Whether GitHub eventually disables a webhook that
   fails for a long time has not been established; if events stop arriving, check that **Active** is
   still ticked under **Webhook** in the App's settings.
2. Add to `config.toml`:

    ```toml
    [events]
    source = "delivery-log"
    ```

3. Run `biffo-fleet doctor` (it checks the delivery log and skips the AWS checks), then
   `biffo-fleet run` under your supervisor, or `biffo-fleet service install` (no `--queue-url`) to
   write a systemd unit with no AWS settings.

### How the delivery log is read

- The log is polled about every 20 seconds. Failed reads are retried with a back-off.
- The read position is `delivery-log.json` in the state directory. A delivery stays in it until it
  has been handled, so one cut off by a restart, or deferred, is delivered again. As with SQS, a
  delivery whose handling raised an error is logged and not retried.
- Deliveries are de-duplicated by GUID, so pressing **Redeliver** on a delivery the fleet has handled
  in the last 7 days does nothing.
- The first start begins from the newest delivery in the log: nothing older is replayed.
- If more than an hour passed between reads and the log no longer reaches back to the last one, the
  poller logs `OUTAGE LONGER THAN THE LOG CAN RECOVER`. Deliveries in between may be lost. Every
  poller start re-checks claimed, ready and waiting items; repeat any other lost event by hand. A
  quiet App can also trigger this message after a long stop, when nothing older is left in the log.
- A delivery that disappears from the log before it could be handled is logged as `LOST`.

## A supervisor

Run `biffo-fleet run` under systemd (or similar) with `Restart=always`. With the SQS source, put
`QUEUE_URL` and `GITHUB_WEBHOOK_SECRET` in the unit's environment (kept out of git). Run
`python3 bin/start_guard.py` as `ExecStartPre` so a bad deploy rolls back to the last good commit.

## Health

The poller touches the heartbeat file (`[paths] heartbeat_path`); its second line holds the
deployed commit. On start it logs `poll: listening on ... at <sha>`.

## A failed permission lookup

An issue is triaged only for a trusted author, and a parked one re-triaged after a body edit only for an editor with
write access. A lookup that fails is not a "no": it is checked again at the following check passes, and
`pending-intake.json` in the state directory keeps the pending check across restarts. Past `retries.per_item` retries
an opened issue waits on the fleet-gap issue; an edited one keeps its labels, is named on that issue, and is checked
again once it closes.

## Claude usage limit

A run that ends on a usage limit (or the API's rate-limit or overloaded error) pauses the whole fleet until the
reset time, or for 30 minutes when none is given. The run is not charged as an attempt and its item keeps its state.
No agent starts during the pause; work that needs none carries on. The poller resumes by itself two minutes after
the reset and runs again what it deferred: first the pull requests the pause cut short, then the `ready` issues and the
`waiting` re-checks side by side, as at startup. The log shows `usage-limit: PAUSE` and `usage-limit: RESUME`, and
`usage-limit.json` in the state directory holds the pause and the recent hits. A restarted poller honours it.

When the limit is hit on 3 or more of the last 7 days, or one pause lasts more than 6 hours, the fleet opens one
decision issue in its own repo and reuses it.

With `[aws] dashboard_bucket` set, the current pause and the hits of the last 7 days are also
[published to that bucket](install.md#publishing-the-usage-limit-status). A failed write is logged
(`usage-limit: could not publish`) and holds nothing up. The poller also publishes `fleet-metrics.json` there once an
hour (see the same section): a failed upload is logged as `fleet-metrics: could not publish` and holds nothing up.
Without a bucket, `fleet-metrics.json` is still written to the state directory every hour.

## Self-deploy

When the fleet repo is itself enabled, a merged pull request into its default branch makes the
poller fetch the new commit, prepare it in a release directory of its own, run the unit suite and
the startup preflight there, and, only if green, exit so the supervisor restarts it on the new code.
If the new code does not come up after three starts, the start guard resets to the last good commit.

The restart is batched. It happens when no agent is running, or `[self_deploy]
restart_window_minutes` (default 60) after the first merge waiting to go live, whichever is first;
agents keep being dispatched until then. Merges inside that window share one restart, onto the newest
release that passed its checks. `0` restarts after each merge. Once the restart is asked for, the
poller drains for at most 20 minutes. The log shows a waiting release and since when (`release
pending since ...`), as does `pending_since` in `pending-deploy.json` in the state directory. A
restart for any other reason also brings the waiting release in.

## Tests

`scripts/test.sh` runs the unit suite hermetically: a throwaway `HOME`, an invalid token, state
paths in a temp dir, and `gh` / `git push` shimmed to fail with exit 97.

## Documentation

`mkdocs build --strict` builds this site. `python3 scripts/gen_reference.py --check` verifies the
generated reference pages match the code; run it without `--check` to regenerate.
