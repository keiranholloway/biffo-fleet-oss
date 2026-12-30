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
running container: upgrading means a new image. Update the source checkout, build, and replace the
container. The volume is kept.

```sh
git pull --ff-only
docker build -t biffo-fleet .
docker stop biffo-fleet
docker rm biffo-fleet
docker run --rm -v biffo-fleet-data:/data biffo-fleet doctor
docker run -d --name biffo-fleet --restart unless-stopped --stop-timeout 1260 --memory 20g --memory-swap 20g --cap-drop ALL --security-opt no-new-privileges -v biffo-fleet-data:/data biffo-fleet
```

If you use the published image, replace the first two commands with the `docker pull` and `docker tag`
of [Install](#install).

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

Only the tools listed above. A repo whose tests or hooks need another toolchain (Node, Terraform, a
browser, a database) needs an image of your own built `FROM biffo-fleet`; switch to `USER root` to
install it, then back to `USER 10001:10001`.
