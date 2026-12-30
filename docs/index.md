# biffo-fleet

biffo-fleet is a fleet of Claude agents that works the issues and pull requests of the GitHub
repositories you enable. It is event-driven: a GitHub App delivers webhooks, a small ingress
forwards them into a queue, and a poller on a machine you control picks each one up and runs the
right agent.

What it does for an enabled repo:

- **Triage** a new issue: ready, needs a person, an epic, or belongs elsewhere.
- **Implement** a ready issue and open a pull request.
- **Prosecute** every pull request: an independent agent tries to prove it is not done.
- **Fix and rebase**: a builder addresses the prosecutor's findings; a rebaser resolves conflicts.
- **Merge** when the prosecution survives with confidence, then **verify** and **close** the issue
  only when its need is actually met.
- **Stop and ask** when it cannot proceed: the item gets `needs-human` and a person decides.

## How it hangs together

```
GitHub App webhook -> API Gateway -> Lambda -> SQS -> poller (outbound-only) -> agents -> GitHub
```

Nothing calls in to the machine that runs the work: the poller long-polls the queue. The ingress
is a Terraform module (`deploy/terraform`) that you apply; the fleet never applies infrastructure.

## Where to go next

| I want to... | Read |
|---|---|
| understand the vocabulary | [Concepts](concepts/index.md) |
| use the fleet on my repos | [Working with the fleet](working/index.md) |
| install and run it | [Operating](operating/install.md) |
| install it for an organisation, or have an agent do it | [Installing for an organisation](operating/organisation.md) |
| look up a setting, label or route | [Reference](reference/index.md) |
| know what it can do to my machine | [Security model](security/index.md) |
| add behaviour of my own | [Extending](extending/index.md) |
| know why it is built this way | [Architecture](architecture/index.md) |

## Licence

MIT. See `LICENSE`.
