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
| `fleet-repo` | `[repos] fleet is empty` (warning) | No fleet fault issue is filed. A fault that stops an issue or pull request puts it at `needs-human` with the cause in a comment; any other fault (low disk space, a read-only token that cannot be minted) is only in the fleet's log. To have faults filed as issues, set `[repos] fleet` to the repo holding this fleet's own code, with the App installed on it; otherwise watch the log. |
| `could-not-run` | `<owner/repo>: tests could not run: ...` (warning) | Agents reported that they could not run that repo's tests for the named causes (one line per repo), last on the date and PR or issue shown. Add each missing library, tool or version to the fleet's environment. The line goes when the repo's `[smoke.commands]` command next passes, or 14 days after the last report. |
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
| `agent-path` | `several units in <dir> run the poller`, `<unit> could not be read` or `<unit> sets no PATH` (warning) | The runtime and smoke checks could not read the agents' `PATH`, so they use the `PATH` of the process running them, which may give other answers than the poller's. The poller unit is `biffo-fleet-poller.service`, or any other `.service` file in `~/.config/systemd/user` whose `ExecStart` runs the poller (enabled ones first). Its drop-ins (`<unit>.d/*.conf` and the like, in the same directory) apply over it, as in systemd; drop-ins in other directories are not read. Leave one, with an `Environment=PATH=` line; under another supervisor, run `doctor` with the `PATH` it gives the poller. `no unit in <dir> runs the poller` is reported as OK, being normal there; with systemd it means the poller service is not installed where `doctor` looks. |
| `runtime:<owner/repo>` | `<file> declares <runtime> <version>, but installed is <version>` or `... is not installed` (warning) | The repo's `.nvmrc`, `.python-version` or `engines.node` (read on its base branch) names a runtime the agents do not have, so they cannot test it as its CI does. Node is compared by major, Python by feature release (3.12 is not 3.13), a range such as `>=20` by whether it admits the installed major. Install the declared version where the agents' `PATH` finds `node` or `python3` (the installed poller unit's `PATH`, when there is one). A repo with a `uv.lock`, at the root or in a subdirectory, is compared with the Python `uv` would choose for its `.python-version` without downloading one, not with `python3`; the warning then reads `uv has no matching Python installed`, fixed by `uv python install <version>`. |
| `runtime:<owner/repo>` | `could not be checked` (warning) | A declaring file, the base branch or the installed version could not be read or parsed (an alias such as `lts/*` is not read). It is not a match. |
| `smoke:<owner/repo>` | `missing shared library ...`, `<file> declares ...`, `dependency install: ...`, `missing package manager: ...`, `smoke command ...` or `could not be run` | Only for a repo in `[smoke.commands]`: the command did not pass on a fresh checkout of the base branch, in the environment agents get. Add what the cause names where the agents run (see [Extra tools](organisation.md#extra-tools)), or correct the command. |

## `biffo-fleet setup`

`setup` runs the checks above as its `doctor` step. When it stops, apply what it prints and run it
again; finished steps are skipped.

A run that stops before it writes `config.toml` may still have created the App on GitHub. Look under Developer
settings, GitHub Apps (in the organisation's settings if you used `--org`). If `setup` said the App WAS created,
follow that message. Otherwise delete the App before running again, or give the new one another name with `--name`:
App names are unique on GitHub.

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
