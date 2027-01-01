# Running in a container

The image runs the fleet with the no-AWS event source
([Running without AWS](running.md#running-without-aws)): no AWS account and no Terraform. It bundles
Python, `git`, `gh`, `openssl` and Claude Code at pinned versions and runs as a non-root user (uid
10001). Read [the security model](../security/index.md#the-container-image) first.

For a repo in a GitHub organisation, follow [Installing for an organisation](organisation.md) instead.

You need Docker on a Linux host you can give to the fleet, a GitHub account or organisation, and a
Claude login or Anthropic API key. The container needs neither the Docker socket nor privileged mode.

## Install

Pull the released image and give it the short name the commands below use. Use a version such as
`:0.1.0` instead of `:latest` to choose one. The published image is for `linux/amd64`. A fork
publishes under its own name, `ghcr.io/<its owner>/<its repo>` in lower case.

```sh
docker pull ghcr.io/keiranholloway/biffo-fleet-oss:latest
docker tag ghcr.io/keiranholloway/biffo-fleet-oss:latest biffo-fleet
```

Where there is no published image, or on another architecture, build it from a source checkout:

```sh
docker build -t biffo-fleet .
```

1. **Create the volume.** Config, state, caches and credentials all live in it, mounted at `/data`
   (the container user's home directory). The image itself holds no secret.

    ```sh
    docker volume create biffo-fleet-data
    ```

2. **Sign Claude in.** The command prints an address: open it, approve, and paste the code it gives
   you back into the terminal. The login is stored in the volume (`/data/.claude`), so every later
   container on the volume is signed in, including after an upgrade.

    ```sh
    docker run -it --rm -v biffo-fleet-data:/data --entrypoint claude biffo-fleet auth login
    ```

    To use an API key instead, skip this step and add `-e ANTHROPIC_API_KEY` to this and every later
    `docker run`.

3. **Run setup.** It publishes port 8765 to the host only, for GitHub's redirect after you approve
   the App. On a remote host, first forward the port with `ssh -L 8765:127.0.0.1:8765 <host>`.

    ```sh
    docker run -it --rm -p 127.0.0.1:8765:8765 -v biffo-fleet-data:/data biffo-fleet setup --bind 0.0.0.0
    ```

    `setup` asks for your GitHub login, checks that it exists on GitHub, then does these steps:

    1. Creates the GitHub App: open `http://127.0.0.1:8765/` in a browser and approve it. This is
       a new, private App that you own, separate from any App you already have; creating it is
       expected, so approve it. The fleet needs its own App for its identity (what it acts as on
       GitHub), for its tokens (short-lived, scoped to the repos you enable), and for the App's
       delivery log, which the no-AWS event source reads to see new events. (With no
       way to reach the port, use the
       [pasted code](install.md#over-ssh-or-in-a-container).) Add `--org <org>` to create the App
       under an organisation.
    2. Prints the App's installation page and waits until you have installed it.
    3. Asks "Only pick up issues with this label" (blank = every new issue; `--intake-label` answers
       it). See [Label-only intake](#label-only-intake).
    4. Lists the repos the App can see, enables the ones you choose and creates their labels.
    5. Runs `doctor`. If a check fails, apply the printed fix and run the same command again.

    It selects the no-AWS event source, and skips the service step: there is no systemd in a
    container. Running it again on the same volume resumes an interrupted run, and changes nothing
    on a finished one. A re-run keeps the login already saved and does not ask again: see
    [Correcting the owner login](#correcting-the-owner-login).

4. **Start the poller.** It runs in the foreground of the container; `-d` detaches the container.

    ```sh
    docker run -d --name biffo-fleet --restart unless-stopped --stop-timeout 1260 --memory 20g --memory-swap 20g --cap-drop ALL --security-opt no-new-privileges -v biffo-fleet-data:/data biffo-fleet
    docker logs -f biffo-fleet
    ```

5. **Open a test issue** in the enabled repo and add the `ready` label (if you chose an intake label,
   add that one instead).

To enable another repo later, first add it to the App's installation on GitHub if that covers only
selected repositories. Then onboard it and restart so every part of the poller sees it:

```sh
docker exec biffo-fleet biffo-fleet onboard acme/gadgets
docker restart biffo-fleet
```


## Label-only intake

The fleet can work only the issues that carry a label you choose. Choose it when `setup` asks, or add
`--intake-label biffo-fleet` to the `setup` command in step 3.

To turn it on for an existing install, [upgrade](#upgrading) to an image that has it, then run `setup`
again on the same volume:

```sh
docker run -it --rm -v biffo-fleet-data:/data biffo-fleet setup --intake-label biffo-fleet
```

This saves the label, creates it in every enabled repo and runs `doctor`; the running poller reads the
new config without a restart. `--intake-label ''` turns the filter off again. The image uses the
delivery-log source, so there is no Terraform variable to set (on an AWS edge it is `intake_label`; see
[Installing](install.md#label-only-intake)).

[Working with the fleet](../working/index.md#label-only-intake) says what starts work, which pull requests
are worked and what the limits are. The label is an intake filter, **not a security boundary**: anyone who
can add it can start work ([Security model](../security/index.md#the-intake-label)).

## Correcting the owner login

`setup` saves your login in `[owners] logins` and does not ask for it again. Comments from logins
not listed there are not treated as the owner's. To correct it, set it in the volume's config (the
image has no text editor), then restart the poller if it is running:

```sh
docker run --rm -v biffo-fleet-data:/data --entrypoint sed biffo-fleet -i 's/^logins = .*/logins = ["YOUR-LOGIN"]/' /data/.config/biffo-fleet/config.toml
docker restart biffo-fleet
```
## Memory limit

On a systemd host the agents run in a memory-capped slice. A container has no systemd, so the poller
logs `agents run without a memory-capped scope` and **the container's limit is the only one**: set
it. `--memory 20g --memory-swap 20g` allows the agents about what the systemd install does (18G) plus
the poller, with no swap. There is no per-agent cap, so one runaway agent can use the whole limit;
the kernel then kills a process in the container. On a smaller host, lower the limit and run fewer
events at once, for example `--memory 8g --memory-swap 8g -e FLEET_MAX_CONCURRENCY=1`.

## Disk headroom

The poller starts no agent while the disk is short. It measures the **whole filesystem that holds the
data volume** (its work directory, under `/data`), not what the fleet has filled. A named volume
normally sits on the filesystem of Docker's data directory, which is often the host's root disk, so
other files on the host count too.

By default, dispatch is deferred above 85% of that filesystem's space or inodes. The deferral is logged
(`tmp-headroom: deferring dispatch, ...`) with the filesystem's mount point and device as the
container sees them. Either free space on the host, or change the limit with one of these keys in
`[agents]` ([Config keys](../reference/config.md)):

- `headroom_min_free_gb = 10`: require that many GB free instead of a percentage. Suits a large
  shared disk. Inodes are still judged by `headroom_percent`.
- `headroom_percent = 95`: keep the percentage and raise it.

The image has no text editor, and `setup` writes no `[agents]` table, so append one:

```sh
docker run --rm -v biffo-fleet-data:/data --entrypoint sh biffo-fleet -c 'printf "\n[agents]\nheadroom_min_free_gb = 10\n" >> /data/.config/biffo-fleet/config.toml'
```

If the file already has an `[agents]` table, add the line under it instead: a second `[agents]` header
makes the file invalid. The running poller reads the new limit without a restart.

Work directories that no live run holds are removed when the poller starts, and at most hourly after
that once they have been untouched for an hour. A deferral logs the largest fleet-owned and other
entries in the work directory.

## Stopping

`docker stop biffo-fleet` sends SIGTERM. The poller stops taking new agent work, waits for the agents
already running (up to 20 minutes) and exits; an idle poller exits within about 20 seconds.
`--stop-timeout 1260` gives it that long before Docker kills it. If you cannot wait,
`docker stop -t 30 biffo-fleet` cuts running agents off; the next start releases their claims.

## Persistence

The volume `biffo-fleet-data` outlives the container. It holds the config, the App's private key and
webhook secret, the Claude login, the delivery-log read position, other state, caches and agents'
checkouts. Use a named volume as shown: a bind-mounted host directory must be owned by uid 10001.

To back it up (the archive contains the App's private key, so protect it):

```sh
docker run --rm -v biffo-fleet-data:/data --entrypoint tar biffo-fleet -C /data --exclude=./.cache -czf - . > biffo-fleet-data.tar.gz
```

## Upgrading

**Self-deploy is off in the container.** A merge into the fleet's own repository changes nothing in a
running container: upgrading means a new image and a new container on the same volume. The GitHub App,
the Claude login, your config and the enabled repos are all on the volume, so you do not run `setup`
again, and nothing changes in GitHub's settings.

Before you start:

- Read the notes for every version after yours in `CHANGELOG.md`, and
  [Notes for particular versions](#notes-for-particular-versions) below. This prints the version you run:

    ```sh
    docker exec biffo-fleet python3 -c 'import importlib.metadata as m; print(m.version("biffo-fleet"))'
    ```

- The `docker run` commands here have the values of [Install](#install). Where they start the fleet, keep the memory
  limit and the environment settings you started your container with: put your own `--memory` and `--memory-swap` in
  place of `20g`, and add every `-e` you used, such as `-e FLEET_MAX_CONCURRENCY=1`. The
  [organisation guide](organisation.md#5-start-it), for example, starts with 8g and one job at a time. If you start the
  container with anything else beyond Install's command, such as `-e ANTHROPIC_API_KEY`, add it to every `docker run`
  here, `doctor` included. This prints your container's limit in bytes, then its environment (which includes any API
  key):

    ```sh
    docker inspect -f '{{.HostConfig.Memory}} {{.Config.Env}}' biffo-fleet
    ```

- If you want a backup, make it as in [Persistence](#persistence).

1. **Keep the current image** under a second name, so that you can [go back](#going-back-to-the-previous-version):

    ```sh
    docker tag biffo-fleet biffo-fleet:previous
    ```

    Do this once for each upgrade. If a later step fails and you start again, skip it, for an image of your own
    too: step 2 moves the name to the new version, so tagging again would replace the copy you kept.

2. **Get the new image** while the old container keeps working. Put the version you want in place of `X.Y.Z`:

    ```sh
    docker pull ghcr.io/keiranholloway/biffo-fleet-oss:X.Y.Z
    docker tag ghcr.io/keiranholloway/biffo-fleet-oss:X.Y.Z biffo-fleet
    ```

    If you build from a source checkout instead: `git pull --ff-only && docker build -t biffo-fleet .`

    If you run an image of your own built on this one, do step 1 for that image too, and then build it
    again. Use its name in place of `biffo-fleet` as the image, the last word before any `doctor`, in the
    commands below.

3. **Check your config and login with the new image.** Do not go on until this passes; the old
   container is still running and is not affected.

    ```sh
    docker run --rm --cap-drop ALL --security-opt no-new-privileges -v biffo-fleet-data:/data biffo-fleet doctor
    ```

4. **Replace the container.** `docker stop` waits for running agents to finish, which can take 20
   minutes ([Stopping](#stopping)). `docker rm` removes the container, not the volume. In `docker run`, keep your
   own memory limit and `-e` settings, as under "Before you start".

    ```sh
    docker stop biffo-fleet
    docker rm biffo-fleet
    docker run -d --name biffo-fleet --restart unless-stopped --stop-timeout 1260 --memory 20g --memory-swap 20g --cap-drop ALL --security-opt no-new-privileges -v biffo-fleet-data:/data biffo-fleet
    docker logs -f biffo-fleet
    ```

5. **Check it.** The command above that prints the version should print the new one. Then give the fleet one
   small issue and follow it to the end before you give it more work.

Never remove the volume `biffo-fleet-data` in an upgrade: that deletes the App's key and the Claude login.

### Going back to the previous version

Start the image you kept in step 1, on the same volume. Here too, keep the memory limit and `-e` settings you
started your container with, in place of the values shown:

```sh
docker stop biffo-fleet
docker rm biffo-fleet
docker tag biffo-fleet:previous biffo-fleet
docker run -d --name biffo-fleet --restart unless-stopped --stop-timeout 1260 --memory 20g --memory-swap 20g --cap-drop ALL --security-opt no-new-privileges -v biffo-fleet-data:/data biffo-fleet
```

If you run an image of your own, such as `biffo-fleet-tools`, also run
`docker tag biffo-fleet-tools:previous biffo-fleet-tools` before the `docker run`, and end the `docker run` with
`biffo-fleet-tools` instead of `biffo-fleet`.

An older version ignores config keys it does not know. Issues, comments and labels the newer version
made on GitHub stay as they are.

### Notes for particular versions

**0.3.0**, from 0.2.1:

- Nothing in your config has to change: every new key is optional (see `config.example.toml`).
- A short test command per repo under `[smoke.commands]` lets `doctor` and each start of the poller check that
  agents can run that repo's tests. `doctor` also warns when a repo declares a Node or Python version that the
  agents do not run ([Toolchain warnings and faults](#toolchain-warnings-and-faults)).
- More is held for you. What a review of a review-filed issue's pull request finds waits at `needs-human`
  until an owner replies `Approve`. One issue, "Fleet held items", lists everything held.
- An issue too large for one run is split by the fleet into 2 to 6 smaller ones.
- An image of your own no longer needs `-o Acquire::Check-Valid-Until=false` for `apt-get update`.

## Uninstalling

```sh
docker stop biffo-fleet
docker rm biffo-fleet
docker volume rm biffo-fleet-data
docker image rm biffo-fleet
```

Removing the volume deletes the App key and the Claude login on this host. Then delete the App from
its GitHub settings page (Advanced, Delete GitHub App), and revoke any API key you gave the
container. Labels the fleet created in your repos are left alone.

## What the image does not include

Only the tools listed above. A repo whose tests or hooks need another toolchain (Node, `make`, `uv`,
Terraform, a browser, a database) needs an image of your own built `FROM biffo-fleet`; switch to
`USER root` to install it, then back to `USER 10001:10001`. For Debian packages, follow the example under
[Extra tools](organisation.md#extra-tools).

The commands the fleet itself runs for a repo, beyond what the image holds:

| Repo contents | Command |
| --- | --- |
| `pnpm-lock.yaml` | `pnpm` |
| `yarn.lock` | `yarn` |
| `package-lock.json` or `package.json` | `npm` |
| a `check(npm_published, ...)` wait | `npm` |
| a core upgrade (biffo template instances) | `npx` |

Your repo's own tests and hooks may need more (`make`, `uv`). This recipe adds Node, `make` and `uv`:

```dockerfile
FROM biffo-fleet
USER root
RUN set -eu; \
    apt-get -o Acquire::Check-Valid-Until=false update; \
    apt-get install -y --no-install-recommends make nodejs npm; \
    rm -rf /var/lib/apt/lists/*; \
    npm install --global pnpm yarn; \
    pip install --no-cache-dir uv
USER 10001:10001
```

When a package manager the fleet needs is missing, it comments `Fleet fault: ... is not installed
where the fleet runs` on the issue or PR, naming the command, and keeps the work to try again later.
Nothing needs relabelling: run your new image on the same volume.

### A system library and another Node major

Say a repo pins Node 24 and its tests load `libcurl.so.4`. Debian's `nodejs` is Node 20, so this recipe takes a
pinned Node 24 from the official Node image, and installs the library with apt. Save it as `Dockerfile` in an
empty directory:

```dockerfile
FROM node:24.23.0-trixie-slim@sha256:83079001d4ca6bf276035aa1c7b819b9542fc87a858a4fdc52ccc014bbf92143 AS node
FROM biffo-fleet
USER root
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN set -eu; \
    ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm; \
    ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx; \
    apt-get -o Acquire::Check-Valid-Until=false update; \
    apt-get install -y --no-install-recommends libcurl4t64; \
    rm -rf /var/lib/apt/lists/*
USER 10001:10001
```

For another major, use that version's `-trixie-slim` tag and its digest, so that Node is built for the same
Debian release as the fleet image. Do not also install Debian's `nodejs` or `npm`. On why `apt-get update` carries
`Check-Valid-Until`, see [Extra tools](organisation.md#extra-tools).

#### Finding the package for a missing library

An error such as `libcurl.so.4: cannot open shared object file` names a file, not a package. Search Debian's
[package contents](https://packages.debian.org/search?searchon=contents&mode=filename&suite=trixie&keywords=libcurl.so.4)
for the file name, or ask the image's own archive:

```sh
docker run --rm --user root --entrypoint sh biffo-fleet -c 'apt-get -o Acquire::Check-Valid-Until=false update && apt-get install -y apt-file && apt-file -o Acquire::Check-Valid-Until=false update && apt-file search /libcurl.so.4'
```

Each result reads `package: path`. Here the package is `libcurl4t64`.

#### Checking the new image before using it

1. Build it under its own name, so the running container and `biffo-fleet` stay as they are:

    ```sh
    docker build -t biffo-fleet-tools .
    ```

2. Give the repo a smoke command: a short command that fails when the toolchain is wrong, such as the unit tests
   of one small package. The image has no text editor, so append it to the config in the volume, with your repo
   and command:

    ```sh
    docker run --rm -v biffo-fleet-data:/data --entrypoint sh biffo-fleet -c 'printf "\n[smoke.commands]\n\"acme/widgets\" = \"npm test\"\n" >> /data/.config/biffo-fleet/config.toml'
    ```

    If the file already has a `[smoke.commands]` table, add the line under it instead: a second header makes the
    file invalid.

3. Run `doctor` in the new image. It checks out the repo's base branch, installs its dependencies and runs the
   command. Use the memory limit you start your container with, in place of `20g`:

    ```sh
    docker run --rm --cap-drop ALL --security-opt no-new-privileges --memory 20g --memory-swap 20g -v biffo-fleet-data:/data biffo-fleet-tools doctor
    ```

4. When the `smoke:` and `runtime:` lines for the repo are `OK`, replace the container as in
   [Upgrading](#upgrading), with `biffo-fleet-tools` as the image name in its `docker run` commands. Build it
   again after each upgrade of `biffo-fleet`.

#### Toolchain warnings and faults

| What you see | What it means |
| --- | --- |
| `doctor`: `[WARN] runtime:<repo>` | The repo's `.nvmrc`, `.python-version` or `engines.node` declares a version the agents do not run, or it could not be checked. `doctor` still passes. |
| `doctor`: `[FAIL] smoke:<repo>` | The smoke command did not pass. The line gives the cause, such as the missing shared library or the failed install. |
| `doctor`: `[WARN] could-not-run` | An agent reported that it could not run the repo's tests. See [Troubleshooting](troubleshooting.md). |
| An issue titled `FLEET FAULT (Critical)` | The smoke command failed when the poller started. |
| An issue titled `FLEET FAULT (Standard): runtime mismatch ...` | A declared version differs, with no smoke command failure. |

The poller makes these checks at each start and files the issues in the `[repos] fleet` repo; with none set, the
cause is only in `docker logs`.
