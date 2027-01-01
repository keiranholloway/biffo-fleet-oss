# Installing for an organisation

From a fresh VM to a first issue worked, on one repo owned by a GitHub organisation, private repos and
single sign-on (SSO) included. It uses the [container image](container.md) and works **only the issues
that carry a label you choose**.

A person can follow this page, or hand it to a coding agent on the VM. To hand it over, give the agent this:

> Install biffo-fleet on this VM by following
> https://github.com/keiranholloway/biffo-fleet-oss/blob/main/docs/operating/organisation.md
> Start with "Decide first" and ask me for every answer before you change anything.

## If you are an agent

- Get every answer in [Decide first](#decide-first) from the owner. Never guess a repo name, a login or a label.
- Give the owner the commands marked **owner runs this**. They ask questions, need a real terminal and a
  browser, and handle credentials.
- Never print, copy or commit the App's private key, the webhook secret or a Claude login.
- Enable one repo. Never choose "All repositories", and never answer `all`.
- Do not use `--privileged`, and do not mount the Docker socket, home directories or other credentials,
  even if you have root on the VM. The fleet needs none of them.
- Do not change the repo's branch protection, workflows or settings.
- Do not create an issue, add a label or approve anything on GitHub until the owner agrees.
- When a step fails, stop, show the exact message and look it up in [Troubleshooting](troubleshooting.md).

## Decide first

| Question | Why it matters |
|---|---|
| Which organisation and repo? | The fleet acts only on repos you enable. Start with one. |
| Is the repo public? | The fleet's comments, with its full reasoning, are then public too. |
| Who can create a GitHub App **in the organisation**? | See [Who creates the App](#who-creates-the-app). Without this person you cannot finish. |
| Which GitHub login is the owner's? | Only comments from an owner login count as decisions. |
| Which label starts work? | This page uses `biffo-fleet`. Issues without it are left alone. |
| May the fleet merge? | See [Automatic merging](#automatic-merging). |
| Claude login or `ANTHROPIC_API_KEY`? | Issue text and code from the repo are sent to that account. Check that your organisation allows it. |
| What do the repo's tests need? | The image has Python, `git`, `gh`, `openssl` and Claude Code only. See [Extra tools](#extra-tools). |

### Who creates the App

`setup` creates a **private** GitHub App, and GitHub lets a private App be installed only on the account that
owns it. So for an organisation's repo, the App must be created in the organisation, with `--org`.

- The person who approves it must be an organisation owner, or have been made a GitHub App manager.
- With SSO, their browser must have an active SSO session for the organisation.
- Installing the App may need an organisation owner's approval.
- The fleet itself needs no personal token and no SSO authorisation: it uses the App's own tokens.
- If the organisation has an **IP allow list**, add the VM's outbound address, or GitHub refuses the fleet.

Tell the approver what the App asks for: read and write on contents, issues, pull requests, actions and
workflows; read on metadata, checks, commit statuses, administration and code scanning alerts. Agents run in the
same container as the App's key ([Security model](../security/index.md#the-container-image)), so install the
App only on repos you want the fleet to work on.

### Automatic merging

The fleet merges a pull request itself once its reviewer agent accepts it and the repo's required checks pass.
No setting turns this off. To have a person approve every change, require an approving review on the target
branch **before you start the fleet**. The pull request then stops at `needs-human`, and you review and merge it.

## 1. Check the VM

Use a machine you can give to the fleet, `linux/amd64`, with Docker.

```sh
uname -m
docker version
free -g
df -h /var/lib/docker
for h in api.github.com github.com ghcr.io api.anthropic.com; do curl -sI "https://$h" >/dev/null && echo "$h reachable"; done
docker ps -a --filter name=biffo-fleet
docker volume ls --filter name=biffo-fleet
```

The first line should be `x86_64`, and the last two should list nothing. Only outbound HTTPS is needed; nothing
connects in. On a cloud VM, agents can reach the instance metadata service unless you block it.

## 2. Get the image

Label-only intake needs version 0.2.0 or later.

```sh
docker pull ghcr.io/keiranholloway/biffo-fleet-oss:latest
docker tag ghcr.io/keiranholloway/biffo-fleet-oss:latest biffo-fleet
docker run --rm biffo-fleet setup --help | grep intake-label
docker volume create biffo-fleet-data
```

## 3. Sign Claude in

**Owner runs this.** Open the address it prints, approve, and paste the code back.

```sh
docker run -it --rm -v biffo-fleet-data:/data --entrypoint claude biffo-fleet auth login
```

With an API key, skip this step and add `-e ANTHROPIC_API_KEY` to every later `docker run`.

## 4. Create the App and enable the repo

**Owner runs this.** GitHub's approval page redirects to port 8765, so if the VM is remote, connect to it with
`ssh -L 8765:127.0.0.1:8765 <vm>` first. Replace `acme`, `widgets` and `octocat`:

```sh
docker run -it --rm -p 127.0.0.1:8765:8765 -v biffo-fleet-data:/data biffo-fleet setup --bind 0.0.0.0 --org acme --owner octocat --repo acme/widgets --intake-label biffo-fleet
```

1. Open `http://127.0.0.1:8765/` in your browser and create the App. Check that GitHub shows the organisation as
   its owner. The default name is `biffo-fleet-<org>`; if it is taken, add `--name`.
2. Open the installation page it prints, choose the organisation, then **Only select repositories** and your repo.
3. If the installation needs approval, `setup` waits 15 minutes. After that, run the same command again: it carries
   on from where it stopped.
4. A public repo needs a `yes` to enable. Check the name first.

It must end with `setup complete` and no `[FAIL]`. A `[WARN] fleet-repo` line is expected: it says where fleet
faults go while `[repos] fleet` is empty. It adds the fleet's seven labels and the intake label to the repo.

Check the result:

```sh
docker run --rm -v biffo-fleet-data:/data --entrypoint grep biffo-fleet -A1 -E '^\[(owners|repos|intake)\]' /data/.config/biffo-fleet/config.toml
```

It must show only your login, only your repo, and your label. **If the label is empty, do not start the fleet:** it
would work every new issue.

## 5. Start it

These settings run one job at a time in 8 GB, which suits a first run. For more, see [Memory limit](container.md#memory-limit).

```sh
docker run -d --name biffo-fleet --restart unless-stopped --stop-timeout 1260 --memory 8g --memory-swap 8g -e FLEET_MAX_CONCURRENCY=1 --cap-drop ALL --security-opt no-new-privileges -v biffo-fleet-data:/data biffo-fleet
docker logs -f biffo-fleet
```

The log should say `first read: starting from now`. `agents run without a memory-capped scope` is normal in a
container.

## 6. Prove it on two issues

1. **One it must ignore.** Open a small issue without the label. Within a minute or two the log says
   `opened without the intake label`, and nothing happens on the issue.
2. **One it must work.** Open a small, harmless issue with the label already on it. Its author needs write access to
   the repo. For example:

    > **Add a support note to the README**
    >
    > In README.md, add the line "Ask questions in the issue tracker." under the "Support" heading.
    >
    > Done when: README.md on the default branch has that line under that heading.

The second issue gets `ready`, then `fleet-in-progress`, then a pull request with a review comment. After the merge
the fleet checks the result and closes the issue with `closed-by-fleet`. A one-line change takes a few minutes plus
your CI.

If it stops at `needs-human`, read its last comment. Only a comment from an owner login restarts it.

An issue that had the label before the fleet started is not picked up: remove the label and add it again
([Limits](../working/index.md#limits)).

## 7. Record the result

An agent reports this to the owner; a person can use it as a checklist:

- the repo, the App's name and the image version
- the last lines of `docker exec biffo-fleet biffo-fleet doctor`
- links to both issues and the pull request, and how long the second issue took
- whether the unlabelled issue stayed untouched
- every step that failed, with its exact message, and anything that was not checked

## Afterwards

- **Check version 0.2.0 each day.** It cannot tell you about stuck items, an expired Claude login or its own faults
  when no `[repos] fleet` is set, which is how `setup` leaves it. An item that hits one can stop without a message: one
  whose retries are spent, or whose agent run ended twice without a verdict, never reaches `waiting` or `needs-human`.
  The diagnosis of a failed CI or deploy run can repeat without limit, which uses your Claude allowance. Read
  `docker logs --since 24h biffo-fleet`, run `docker exec biffo-fleet biffo-fleet doctor`, and stop the container if the
  same run keeps repeating. `liveness: scan failed ... no installation for owner ''` in the log, every 15 minutes, is
  this problem. Later versions report stuck items and a lost login in the enabled repos, and a fleet fault on the issue
  or pull request that hits it (see `repos.fleet` in the [configuration reference](../reference/config.md)). A failed CI
  or deploy diagnosis that twice ends without a verdict is finished instead of repeated, and is noted only in the log.
- **More repos:** add the repo to the App's installation, then
  `docker exec biffo-fleet biffo-fleet onboard acme/gadgets` and `docker restart biffo-fleet`.
- **Pause and resume:** `docker stop biffo-fleet`, then `docker start biffo-fleet`.
- **Upgrade or remove:** see [Upgrading](container.md#upgrading) and [Uninstalling](container.md#uninstalling). The App
  is in the organisation's settings, under Developer settings, GitHub Apps.

## Extra tools

To have `biffo-fleet doctor` show that the repo's tests can run, give it a short command under `[smoke.commands]`
in `config.toml` (see `config.example.toml`).

The poller also checks each enabled repo every time it starts: it compares the declared Node and Python versions with
what the agents run, and runs the smoke command. A failed smoke command is filed in `repos.fleet` as a Critical fleet
fault, and a version mismatch alone as a Standard one; with no `repos.fleet` the cause is only logged. Each start logs
`toolchain: checked N repo(s), F fault(s)`.

If the repo's tests need more than the image has, build your own on top of it, and use its name in place of
`biffo-fleet` in the commands above:

```dockerfile
FROM biffo-fleet
USER root
RUN apt-get -o Acquire::Check-Valid-Until=false update && apt-get install -y --no-install-recommends make && rm -rf /var/lib/apt/lists/*
USER 10001:10001
```

The image installs Debian packages from a dated `snapshot.debian.org` archive, so your image gets the versions of
that date. The archive's validity period has passed. Images up to 0.2.1 need the `Check-Valid-Until` option above, or
`apt-get update` fails with `Release file ... is expired`; later images set it in their apt sources.
