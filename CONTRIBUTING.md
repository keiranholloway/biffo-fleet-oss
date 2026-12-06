# Contributing to biffo-fleet

Thanks for helping. biffo-fleet is provided as is, with no support and no maintenance commitment:
there is no guaranteed response to issues or pull requests, and no promise that a change will be
reviewed or merged. Reporting a vulnerability is no different; see [SECURITY.md](SECURITY.md).

A few things are specific to this project.

## Before you start

- Open an issue describing the problem or change first for anything larger than a fix. Write it as
  a specification: what you want, and how we will know it is done.
- Bugs: include the config keys involved (never secrets), the log lines, and what you expected.

## Development

```sh
scripts/test.sh                       # hermetic unit suite; unmocked gh / git push exit 97
scripts/test.sh consumer.test_bounds  # a single module
python3 scripts/gen_reference.py      # regenerate docs/reference after changing config, CLI, labels or routes
mkdocs build --strict                 # the docs must build with no warnings
```

Use `scripts/test.sh`, not bare `unittest discover`: it fakes `HOME`, credentials and state paths so
the suite can never act on a real account. Lint and format with `ruff check` and `ruff format`.

## The rules that will fail a PR

- **Bounds.** Labels, markers, verdict tokens, handlers, triggers, `FLEET_*` switches, agent types
  and check primitives are listed in `fleet-bounds.yml`. A new one needs a bounds-change PR and the
  owner's sign-off (`CODEOWNERS`). Express a need with an existing member where you can.
- **No estate values in code.** Owner logins, org names, App or installation IDs and AWS account
  IDs belong in the operator config (`config.example.toml`), not in the source.
- **One writer, one routing table.** State changes go through `transition()`; agent outcomes map
  through `consumer/routes.py`.
- **Reference docs.** `python3 scripts/gen_reference.py --check` must pass; a new config key or
  environment variable needs a description in that script.
- **Tests.** Behaviour changes come with a test. Keep the suite hermetic.
- **Changelog.** Do not edit `CHANGELOG.md`. Add your entry as a new file,
  `changelog.d/<issue>.<added|changed|fixed>.md`; see [changelog.d/README.md](changelog.d/README.md).
  CI fails a pull request that edits `CHANGELOG.md` unless it is a release.

## Pull requests

Keep them small and on one topic. Say what changed and why, and how you verified it. By
contributing you agree your contribution is licensed under the project's licence (MIT).

## Conduct and security

See [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md). Report vulnerabilities privately as described in
[SECURITY.md](SECURITY.md), not in an issue.
