# Troubleshooting

## `biffo-fleet doctor`

`doctor` prints one line per check, `[OK  ]`, `[WARN]` or `[FAIL]`, and a `fix:` line under
anything not OK. It exits 1 when any check failed. The check names below are the ones it prints.

| Check | Message | Meaning and fix |
|---|---|---|
| `tool:claude` | `not found on PATH` | Install Claude Code and put `claude` on `PATH`. |
| `tool:gh` | `not found on PATH` | Install the GitHub CLI and put `gh` on `PATH`. |
| `tool:git` | `not found on PATH` | Install git with your package manager. |
| `tool:openssl` | `not found on PATH` | Install openssl; it signs the App's JWT. |
| `claude-login` | `the login is missing, expired or rejected` | Run `claude auth login` on the machine, or set a valid `ANTHROPIC_API_KEY`. |
| `config` | `... does not exist` | Run `biffo-fleet init`. |
| `config` | `[app] id is empty`, `[owners] logins is empty` | Set the value in `config.toml` or re-run `init`. |
| `config` | `no enabled repos` | Run `biffo-fleet onboard owner/repo`. |
| `config` | `App key ... is missing` | Put the App's private key at `[app] key_path`. |
| `config` | `App key ... is readable by others` | `chmod 600` the key. |
| `config` | a TOML or type error naming a key | Fix that key (compare `config.example.toml`). |
| `app-permissions` | `could not read the App's installations` | Check `[app] id` and `key_path`; the key must belong to that App. |
| `app-permissions` | `the App has no installations` | Install the App on your account or organisation. |
| `app-permissions` | `<owner> lacks <permission>` | Add the permission in the App's settings, then accept it on the installation. `security_events` is "Code scanning alerts: read"; without it the CodeQL merge gate holds every merge it cannot judge; the poller still starts, and `doctor` reports it. |
| `ingress` | `no [aws] ingress_url configured` (warning) | Set `ingress_url` to your webhook URL to have it probed. |
| `ingress` | `... is unreachable` | Apply the ingress Terraform module and check `[aws] ingress_url`. |
| `sqs` | `QUEUE_URL is not set` | Set `QUEUE_URL` (`service install --queue-url` writes it into the unit). |
| `sqs` | `cannot read <queue>` | Give the machine AWS credentials that may receive from the queue. |
| `delivery-log` | `could not read the App's webhook delivery log` | Only with `[events] source = "delivery-log"`, which runs this instead of `ingress` and `sqs`. Give the App a webhook URL (it need not answer) with **Active** ticked, and check `[app] id` and `key_path`. |
| `labels:<owner/repo>` | `missing <labels>` | Run `biffo-fleet onboard owner/repo`. |
| `labels:<owner/repo>` | `could not list labels` | Install the App on that repo with issues permission. |

## `biffo-fleet setup`

`setup` runs the checks above as its `doctor` step. When it stops, apply what it prints and run it
again; finished steps are skipped.

## Other symptoms

| Symptom | Check |
|---|---|
| Nothing happens on a new issue | Is the repo in `[repos] enabled` (or the enabled file)? Is the App installed on it? Does the queue have messages? |
| `biffo-fleet run --preflight` fails | Read the message: usually `QUEUE_URL`, AWS credentials, or the App key path. |
| `OUTAGE LONGER THAN THE LOG CAN RECOVER` in the log | The delivery log no longer reaches back to the last read. See [Event sources](running.md#event-sources). |
| Deliveries are dropped | The signature did not verify: `GITHUB_WEBHOOK_SECRET` must equal the App's webhook secret. |
| An item sits in `needs-human` | Read its last comment for the cause or decision; reply to resume. |
| Config error at startup | The file is not valid TOML or a value has the wrong type; the message names the key. |
| Poller keeps restarting | See `last-startup-error.txt` and `rolled-back-deploy.json` in the state directory. |
| Bounds guard fails in CI | Something new is not in `fleet-bounds.yml`. Express it with an existing member or open a bounds-change PR. |
