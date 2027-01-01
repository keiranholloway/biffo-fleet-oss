# Installing

This page installs onto a host. To run the fleet from a container image instead, without AWS, follow
[Running in a container](container.md#install): from `docker run` to a running poller, with Claude
signed in inside the container's volume and the same `setup` command.

## Prerequisites

You need all of these before the quickstart. `biffo-fleet doctor` checks them for you.

- **A dedicated machine and Unix user.** Agents run unconfined on that host
  ([Security model](../security/index.md)). Do not install on a workstation you also use.
- **Linux.** With systemd user services `setup` can install the service; without them, as in a
  container, run `biffo-fleet run` under your own supervisor.
- **Python 3.13+**, `git`, `openssl`, and the GitHub CLI `gh` on `PATH`.
- **Claude Code** (`claude`) on `PATH`, signed in as that Unix user (or `ANTHROPIC_API_KEY` set).
- **A GitHub account or organisation** that owns the repos you want the fleet to work on.
- **No AWS account**, unless you choose the SQS event source: then also Terraform, and AWS
  credentials on the machine that may receive from the queue (`sqs:ReceiveMessage`,
  `sqs:DeleteMessage`, `sqs:GetQueueAttributes`).

## Quickstart

1. **Install the package** (`pip install biffo-fleet`, or `pip install .` from a source checkout).

2. **Run setup.**

    ```sh
    biffo-fleet setup
    ```

    It asks for what it needs and does these steps:

    1. Creates the GitHub App through GitHub's App-manifest page, with exactly the permissions and
       events the fleet uses, and writes the key and webhook secret (mode 0600) and `config.toml`.
    2. Prints the App's installation page and waits until you have installed it.
    3. Lists the repos the App can see and enables the ones you choose. It warns before enabling a
       **public** repo and asks you to confirm. Before this it asks "Only pick up issues with this label
       (blank = every new issue)" (see [Label-only intake](#label-only-intake)).
    4. Creates the fleet's labels, and the intake label if you named one, in the enabled repos.
    5. Runs `doctor`. If a check fails, apply the printed fix and run `setup` again. `setup` leaves
       `[repos] fleet` empty, and `doctor` warns about it, saying where fleet faults go
       ([Troubleshooting](troubleshooting.md#biffo-fleet-doctor)).
    6. Where systemd user services are available, offers to install the service. It writes the
       units and prints the lines that start them.

    Events come from the App's webhook delivery log, so no AWS is needed
    ([Running without AWS](running.md#running-without-aws)).

    **Resuming.** `setup` keeps no progress file: it skips each step that the config, GitHub and
    the unit files show is done. Run it again after an interruption; on a finished install it
    changes nothing. To enable more repos later, use `biffo-fleet setup --repo owner/repo`.

3. **Start the service**, with the lines `setup` printed:

    ```sh
    systemctl --user daemon-reload
    systemctl --user enable --now biffo-fleet-poller.service
    loginctl enable-linger "$USER"   # keep it running after you log out
    ```

    Without systemd, run `biffo-fleet run` under your supervisor.

4. **Open a test issue** in the enabled repo, for example "Add a line to the README saying hello",
   and add the `ready` label (if you chose an intake label, add that one instead). Within a minute the issue gains `fleet-in-progress`, and a pull
   request follows. If nothing happens, run `biffo-fleet doctor` and see
   [Troubleshooting](troubleshooting.md).

### Label-only intake

On a shared repo the fleet can work only the issues that carry a label you choose, for example
`biffo-fleet`. It is one label for the whole install, saved as `[intake] label` in `config.toml`. It may
not be one of the fleet's own labels, contain a comma, double quote or line break, or be longer than
50 characters.

**At setup**, answer "Only pick up issues with this label", or pass `--intake-label biffo-fleet` to skip
the question. A blank answer means every new issue, and is saved too, so a later run does not ask again.
`setup` and `onboard` create the label in each enabled repo, and `doctor` fails if an enabled repo lacks it.

**On an existing install**, upgrade first ([Upgrading](#upgrading)). With the AWS ingress, apply the
upgraded module with the label (below). Then run `biffo-fleet setup --intake-label biffo-fleet`. This
saves the label, creates it in every enabled repo and runs `doctor`; the running poller reads the
new config without a restart. `--intake-label ''` turns the filter off again. From then on, open issues
without the label are left as they are, including ones the fleet had already started: add the label to
those you want it to finish. Nothing is backfilled ([Limits](../working/index.md#limits)).

**With the AWS ingress**, the forwarder must be told the label, or it drops the event sent when the label
is added. Set the Terraform variable `intake_label` to the same value, and keep it on every later apply
(after an upgrade, run the `cp` of [Using the AWS ingress](#using-the-aws-ingress-sqs) first):

```sh
terraform -chdir="$HOME/biffo-fleet-ingress/deploy/terraform" apply -var name_prefix=my-fleet -var region=eu-west-1 -var intake_label=biffo-fleet
```

The delivery-log source reads the label from `config.toml` and needs nothing more.

What starts work, and which pull requests are worked, is in
[Working with the fleet](../working/index.md#label-only-intake). The label is an intake filter, **not a
security boundary**: anyone who can add it can start work ([Security model](../security/index.md#the-intake-label)).

### Over SSH or in a container

Where no browser can open on the fleet's machine, `setup` says so (`--no-browser` forces it). When
you approve the App, GitHub sends your browser to `http://127.0.0.1:8765/callback`. Use one of:

- **A forwarded port over SSH.** Connect with `ssh -L 8765:127.0.0.1:8765 <host>`, run `setup`,
  and open the address it prints on your own machine.
- **A published port in a container.** Start the container with `-it -p 127.0.0.1:8765:8765`, run
  `biffo-fleet setup --bind 0.0.0.0`, and open the address on the container's host. Publish to
  `127.0.0.1` only: whoever can reach the port during setup can interfere with creating the App.
  With the fleet's own image, use the commands in [Running in a container](container.md#install).
- **A pasted code, with no port.** Save the page `setup` prints as a `.html` file on your own
  machine and open it. After you approve, the browser fails to load a `127.0.0.1` address: copy it
  from the address bar and paste it into the terminal.

Use `--port` for another port; the published or forwarded port must have the same number on both
sides. In a container the service step is skipped.

### Using the AWS ingress (SQS)

Apply the ingress first; the fleet never applies infrastructure, you apply the module. The installed
package carries it, with the forwarder's code, so no clone is needed. Copy both into a directory of
your own, which then holds the Terraform state; with the virtualenv that has `biffo-fleet` active:

```sh
site="$(python3 -I -c 'import consumer, pathlib; print(pathlib.Path(consumer.__file__).parents[1])')"
mkdir -p ~/biffo-fleet-ingress
cp -r "$site/consumer/_data/deploy" "$site/webhook" ~/biffo-fleet-ingress/
terraform -chdir="$HOME/biffo-fleet-ingress/deploy/terraform" init
terraform -chdir="$HOME/biffo-fleet-ingress/deploy/terraform" apply -var name_prefix=my-fleet -var region=eu-west-1
```

Keep `~/biffo-fleet-ingress`: it is not recreated from anywhere if you lose the state. After upgrading
the package, run the `cp` again (it replaces the module and leaves the state) and `apply`. In a source
checkout, or an editable install of one, skip the copy and use its `deploy/terraform`.

Note the `webhook_url` and `queue_url` outputs, attach the `consumer_policy_arn` policy to the
identity the poller runs as, and give both URLs to `setup`:

```sh
biffo-fleet setup --source sqs --webhook-url https://abc123.execute-api.eu-west-1.amazonaws.com/webhook --queue-url https://sqs.eu-west-1.amazonaws.com/ACCOUNT_ID/my-fleet-events
```

When you run `setup` again, it takes the queue URL from the installed unit or `QUEUE_URL`;
otherwise pass `--queue-url`.

### Publishing the usage-limit status

This is optional. To show the [usage-limit pause](running.md#claude-usage-limit) on a dashboard, name its S3 bucket in
`config.toml` and restart the poller:

```toml
[aws]
dashboard_bucket = "my-fleet-dashboard"
```

The poller then writes the object `fleet-status.json` there, holding only `paused`, `reset_at`, `hits_last_7_days` and `login_lost`:
at start, when a pause is set or extended, on resume and every 15 minutes. It creates no bucket and changes no bucket
setting, so who can read the object is up to the bucket. With no `dashboard_bucket`, nothing is published.

Once an hour the poller also writes `fleet-metrics.json`, to its state directory and, with a `dashboard_bucket`, beside
that object: for each hour of the last 30 days, agent runs by
agent and outcome (verdict, no verdict, interrupted, retried), the Claude usage-limit and GitHub rate-limit pauses,
the stages items passed (triaged, waiting started and ended, claimed, PR opened, merged, closed) and the cost and
tokens from the usage log by agent and model, and what each issue's or PR's runs cost (`item_usage`: repo, number,
agent, outcome, runs and cost; a run the fleet did not start for an item is left out of it), and the closer's runs and
cost by what started them (`closer_triggers`: `after_merge`, `triage_looks_done`, `implementer_already_done`,
`met_wait`, `timed_recheck`, `later_green_run`, `verifier`, `owner_comment`, `epic_completion`, `owner_only`,
`deploy_diagnosis`, `broken_verdict_review`, or `unknown` for a run recorded without one). It holds nothing but repo names, issue and PR numbers
and those fixed names, and reads
nothing from GitHub. The state directory copy is written with or without a bucket; without one nothing is sent to S3
and no AWS credentials are needed. A failed upload is logged (`fleet-metrics: could not publish`), tried again within
the hour and holds nothing up; each file is built afresh, so the next one is complete.

If Claude cannot authenticate (the login is missing or expired, or the API key is rejected), the poller starts no
agent, charges no attempt and keeps the work. It opens one issue in the fleet repo saying to run `claude auth login`,
and shows it as `login_lost` and in the liveness report. It tries one minimal run every 5 minutes and, once that
works, runs the deferred work without a restart. `biffo-fleet doctor` makes the same check.

The identity the poller runs as needs `s3:PutObject` on those two keys. With the AWS ingress, add
`-var dashboard_bucket=my-fleet-dashboard` to the `terraform apply` above and the `consumer_policy_arn` policy grants
it; keep the variable on later applies. With the delivery log, grant it yourself and give the poller AWS credentials
and a region.

## Manual route

The separate commands do what `setup` does, one at a time. This route uses the AWS ingress; apply
it first, as above. For the delivery log, see [Running without AWS](running.md#running-without-aws).

1. **Create the App and write the config.** `init` opens your browser on GitHub's App-manifest
   page, creates the App with exactly the permissions and events the fleet uses, stores the private
   key and webhook secret (mode 0600) next to the config and writes `config.toml`.

2. **Install the App** on your account or organisation, from the App's settings page on GitHub
   (choose the repos you will enable, or all of them).

3. **Check, enable a repo, install the service.** Everything from here is non-interactive.

```sh
biffo-fleet init --owner acme --webhook-url https://abc123.execute-api.eu-west-1.amazonaws.com/webhook
biffo-fleet doctor
biffo-fleet onboard acme/widgets
biffo-fleet service install --queue-url https://sqs.eu-west-1.amazonaws.com/ACCOUNT_ID/my-fleet-events
```

   `doctor` fails until the App is installed (step 2) and `onboard` has created the labels, so run
   it again after `onboard`. Use `--org <org>` with `init` to create the App under an organisation.

4. **Start the service** with the lines `service install` prints (as in the quickstart), then open a
   test issue.

Every key `config.toml` can hold is in [Config keys](../reference/config.md);
`config.example.toml` is a starting point.

## Upgrading

For a container, follow [Upgrading](container.md#upgrading) on the container page instead.

Back up nothing: state is rebuilt from GitHub. Your config, the App's key and the Claude login stay where they are, so
you do not run `setup` again. Read `CHANGELOG.md` and the
[notes for particular versions](container.md#notes-for-particular-versions) first. Then, depending on how you installed:

**Package install** (`pip install biffo-fleet` or `pip install .` into a virtualenv):

```sh
pip install --upgrade biffo-fleet        # or, from a source checkout: git pull && pip install .
biffo-fleet doctor
systemctl --user restart biffo-fleet-poller.service
```

To choose a version, or to go back to an earlier one, name it: `pip install biffo-fleet==X.Y.Z`, then the same last
two commands.

**Clone install** (the unit runs from a git clone):

```sh
git -C /path/to/biffo-fleet pull --ff-only
/path/to/venv/bin/pip install /path/to/biffo-fleet
biffo-fleet doctor
systemctl --user restart biffo-fleet-poller.service
```

If a release adds new keys to `config.example.toml`, they are optional: your config keeps working.
If a release changes the unit template, re-run `biffo-fleet service install --force` and then
`systemctl --user daemon-reload`. Give it every option you installed with, such as `--queue-url`, `--memory-max` and
`--max-concurrency`: it rewrites both unit files, and an option you leave out gets its default (`18G` and 8 agents).
A fleet that has its own repo enabled upgrades itself on merge ([Running](running.md)).

## Uninstalling

```sh
systemctl --user disable --now biffo-fleet-poller.service
rm -f ~/.config/systemd/user/biffo-fleet-poller.service ~/.config/systemd/user/fleet-agents.slice
systemctl --user daemon-reload
pip uninstall biffo-fleet                # skip for a clone install; delete the clone instead
rm -rf ~/.config/biffo-fleet ~/.biffo-fleet-state ~/.cache/biffo-fleet
terraform -chdir="$HOME/biffo-fleet-ingress/deploy/terraform" destroy   # SQS source only: removes the ingress
                                         # (from a source checkout: -chdir=deploy/terraform)
```

Then delete the App from its GitHub settings page (Advanced, Delete GitHub App). Labels the fleet
created in your repos (`ready`, `waiting`, `needs-human`, ...) are left alone; delete them by hand
if you no longer want them.
