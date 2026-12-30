# biffo-fleet

An event-driven fleet of Claude agents that works the issues and pull requests of the GitHub
repositories you enable: it triages issues, implements them, prosecutes every pull request with an
independent agent, fixes what the prosecutor finds, merges, then verifies and closes the issue
only once its need is really met. When it cannot proceed it stops and asks a person.

```
GitHub App delivery log -> poller (outbound-only) -> agents -> GitHub
GitHub App webhook -> API Gateway -> Lambda -> SQS -> poller      (optional AWS ingress)
```

Nothing calls in to the machine that runs the work. State lives in GitHub itself (labels and one
comment per item), and every vocabulary the fleet can express is a finite, reviewed list.

> **Agents run unconfined on the host.** Run biffo-fleet on a dedicated machine and Unix user.
> Read the [security model](docs/security/index.md) before installing.

> **No support.** biffo-fleet is provided as is, for you to use at will: there is no support, no
> maintenance commitment and no guaranteed response to issues or pull requests.

## Quick start

```sh
pip install .
biffo-fleet setup
```

`setup` is one guided command: it creates your GitHub App, waits for you to install it, lets you
choose among the repos it can see, creates their labels, runs `doctor` and, where systemd is
available, offers to install the service. It needs no AWS account (the AWS ingress is
`--source sqs`). If it is interrupted, run it again: it resumes where it stopped. Then start the
service it installed, or run `biffo-fleet run` under a supervisor.

Full steps, including over SSH, in a container and the manual route with the separate commands:
[docs/operating/install.md](docs/operating/install.md).

To install on a VM for a repo in a GitHub organisation, or to have a coding agent do the install, follow
[docs/operating/organisation.md](docs/operating/organisation.md).

## Documentation

The documentation is an MkDocs site in `docs/`:

```sh
pip install mkdocs
mkdocs serve          # or: mkdocs build --strict
```

| Section | |
|---|---|
| Overview, Concepts | what it is and its vocabulary |
| Working with the fleet | filing issues, what you will see, answering `needs-human` |
| Operating | installing, running, upgrading, troubleshooting |
| Reference | config keys, environment variables, CLI, labels, verdict tokens and routes, one page per agent (generated from the code; `python3 scripts/gen_reference.py --check` guards drift) |
| Security model | what it can do to your machine and repos |
| Extending | the extension API, with `biffo` as the example |
| Architecture | the bounded state model (ADR-0020) |

## Development

```sh
scripts/test.sh                       # the hermetic unit suite
scripts/test.sh consumer.test_bounds  # one module
python3 scripts/gen_reference.py      # regenerate docs/reference
```

See [CONTRIBUTING.md](CONTRIBUTING.md). Design history that is not part of the published docs is
in `design/`.

## Licence

MIT. See [LICENSE](LICENSE).
