# Security model

Read this before installing. The fleet runs code that a language model wrote, on a machine you
own, with credentials you gave it.

## Agents run unconfined on the host

Installed on a host, there is **no container or sandbox**. An agent is a `claude` process running as the poller's
Unix user, in a checkout of the target repo, and it can run any command that user can. The
permission settings per agent (`.claude/settings/<agent>.settings.json`) deny mutating `git` and
`gh` verbs, raw network tools and so on, but that is a guard against mistakes, not a security
boundary: a repo's own scripts, hooks and tests execute during a run.

Therefore:

- Run the fleet on a **dedicated machine and a dedicated Unix user**. Do not run it on a
  workstation that holds other secrets or other SSH/cloud credentials.
- Enable only repos whose contents and issue authors you trust. Issue and PR text is untrusted
  input to the agents.
- Give the machine and the App only the access the enabled repos need.
- For a host install, the machine is the boundary.

## The container image

The [container image](../operating/container.md) puts a boundary between the fleet and the host. It
puts **none between the agents and the fleet**.

What it protects, run as documented:

- The host's files, processes and users are out of an agent's reach. Only the `biffo-fleet-data`
  volume is mounted; the Docker socket is not, and the container is not privileged.
- The poller and agents run as a non-root user (uid 10001) that cannot modify the installed code;
  `--cap-drop ALL --security-opt no-new-privileges` removes capabilities and setuid escalation.
- `--memory` bounds how much of the host's memory the fleet can take.

What it does not protect:

- **Agents share the container with the App's private key.** They run as the same user as the poller,
  in the same filesystem, so an agent, or a repo's script, hook or test that runs during one, can read
  the App key, the webhook secret, the Claude login or API key, the config and the state. With the key
  it can act as the App on every installation, with all the App's permissions. The read-only token and
  the `gh` wrapper that agents are given do not prevent this. Keeping the key in a separate container
  from the agents is not implemented.
- Agents can change anything in the volume, including the config and other agents' checkouts.
- The network is not restricted: an agent can reach the internet, other machines on your network and,
  on a cloud host, the instance metadata service. Restrict these outside the container.
- `setup` publishes its redirect port while it runs, to the host's `127.0.0.1` only; no agent runs in
  that container.
- A container shares the host's kernel. It is not a virtual machine.

So enable only repos whose contents and issue authors you trust, give the App only the access they
need, and do not mount host directories, other credentials or the Docker socket into the container.
If the volume may have been exposed, delete the App's private key on GitHub and create a new one.

## Who can make the fleet act

- Deliveries are only acted on for **enabled repos**. The edge Lambda filters by the same list,
  and the poller re-checks it.
- With the SQS source, every delivery's HMAC signature is verified in the poller (not at the edge),
  with the App's webhook secret, before any work is started. A bug in the forwarder can drop a
  message but cannot make an unverified payload do work.
- With the delivery-log source (no AWS), GitHub returns payloads as parsed JSON, so its signature
  cannot be verified. A delivery is trusted only because the poller fetched it from GitHub's API,
  over TLS, with the App's own credentials. Its read position in the state directory holds delivery
  ids and GUIDs, never payloads.
- The author trust checks are the same for both sources.
- A person's comment resumes a `needs-human` item only when it comes from a configured owner
  login.
- Bot-authored comments are ignored, so the fleet does not respond to itself.

## The intake label

`[intake] label` ([Label-only intake](../working/index.md#label-only-intake)) narrows what the fleet
picks up. It is an intake filter, **not a security boundary**: anyone who can add it can start work.

- GitHub lets the triage role and above add labels. Adding the intake label to an issue triggers triage
  only for a person with write access, but someone who can label can also add `ready` beside it. On a pull
  request the label alone is enough: the fleet then reviews it, may push to it and may merge it.
- It does not make issue or pull request text trusted, and it does not limit what an agent can do once it
  runs. A labelled stranger's issue is as untrusted as any other: read it before you label it.
- Removing the label does not stop an agent that is already running.

Everything else on this page applies with or without a label.

## What the fleet can do on GitHub

It acts as your GitHub App with an installation token minted per owner. It can only do what the
App's permissions allow; grant the least you need. Pushes go to `fleet/` branches in your repos;
a deterministic step opens PRs, comments and writes labels, after validating agent output.
Merges follow the prosecutor's verdict and your repo's own branch protection.

Agents are given a read-only token: contents, issues, pull requests, actions, metadata, checks and statuses.
`[agents.readonly_extra_permissions]` adds further read permissions for an owner or repo, for example
`vulnerability_alerts` so an agent can check that Dependabot alerts closed. It is off by default, because such data
(the list of unpatched vulnerabilities, say) is sensitive, and agents read untrusted issue text. A token covers every
repo of the owner's installation, so a repo entry limits which agents get the permission, not which repos they can
read with it. `biffo-fleet doctor` lists the extra permissions in use and fails on one the installation does not
grant; until that is fixed no read-only token is minted and the agents run without one.

Mutating commands the agents themselves run go through the `gh` wrapper (`bin/agent-gh`), which
refuses the verbs an agent must not use.

To check a wait on a public repo whose owner has no installation (an upstream dependency's release, issue
or PR), the fleet reads it with a read-only installation token of one of your installations. That token
reaches public repos only there, and nothing is ever written to such a repo.

## Secrets

- The App's private key: mode 0600, outside the repo, path set in `[app] key_path`.
- Webhook secret and queue URL: environment of the supervised unit, never in git.
- Per-owner credential files (`[credentials.*]`): optional, read-only where they can be, and
  handed to an agent only for the owner of the repo it is working on.

## Infrastructure

The fleet never applies infrastructure. The ingress is a Terraform module that you read and
apply. Its IAM role can only `sqs:SendMessage` to its own queue and write its own logs.

## Reporting a vulnerability

See `SECURITY.md` in the repository.
