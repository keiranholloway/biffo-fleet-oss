# Security model

Read this before installing. The fleet runs code that a language model wrote, on a machine you
own, with credentials you gave it.

## Agents run unconfined on the host

In v1 there is **no container or sandbox**. An agent is a `claude` process running as the poller's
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
- Container isolation is on the roadmap; until then, the machine is the boundary.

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

## What the fleet can do on GitHub

It acts as your GitHub App with an installation token minted per owner. It can only do what the
App's permissions allow; grant the least you need. Pushes go to `fleet/` branches in your repos;
a deterministic step opens PRs, comments and writes labels, after validating agent output.
Merges follow the prosecutor's verdict and your repo's own branch protection.

Mutating commands the agents themselves run go through the `gh` wrapper (`bin/agent-gh`), which
refuses the verbs an agent must not use.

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
