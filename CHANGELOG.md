# Changelog

All notable changes to biffo-fleet are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

A release is a `vMAJOR.MINOR.PATCH` tag whose version equals `project.version` in `pyproject.toml` and
has a section below; see `docs/operating/releasing.md`.

## [Unreleased]

### Changed

- CI runs the deny-list guard on every pull request and push to `main`, from the Actions secret
  `BIFFO_FLEET_DENYLIST_CONTENT`; with the variable `DENYLIST_REQUIRED=true` a missing secret fails CI.
- The project is now licensed under the MIT License.
- Self-deploy restarts are batched: a green release waits until no agent is running, or `[self_deploy]
  restart_window_minutes` (default 60, `0` = after each merge) after the first waiting merge.

### Added

- A Claude usage limit pauses every agent until it resets, instead of counting as failed work. The owner gets one
  decision issue when it keeps happening.
- `biffo-fleet setup`: one guided, resumable command that creates the App, waits for its
  installation, enables the chosen repos, creates their labels, runs `doctor` and offers the systemd
  service. It defaults to the delivery log, and works over SSH and in a container.
- `biffo-fleet service install` writes a unit with no AWS settings when the config uses the delivery
  log; `--queue-url` is then not needed.
- Running without AWS: `[events] source = "delivery-log"` reads events from the App's webhook
  delivery log instead of SQS, with no `boto3` or AWS credentials. SQS stays the default.
- `biffo-fleet delivery-probe`: a read-only report on whether the App's webhook delivery log could
  replace the SQS ingress.

### Fixed

- A closer's `UNVERIFIED` in the fleet's own repo reaches the live verifier agent again. A
  self-verification record holding `[unjudgeable]` entries no longer counts as a verifier run. Beside a
  "poller runs the merged commit" item, the agent is given only the items the fleet's code cannot judge.
- "The poller runs the merged commit (and ...)" is no longer recorded `[pass]` on the commit check
  alone: a parenthesised extra requirement makes the item `[unjudgeable]` once the commit is running.
  Only a parenthesised PR or issue number or commit sha is ignored.
- Finished work in the fleet's own repo no longer stays open because its live item could never be
  verified. "The poller runs the merged commit" is checked by the fleet's own code. The verification
  record marks an item it cannot judge `[unjudgeable]`, apart from one not observed yet
  (`[unverifiable]`): the closer may meet it with quoted evidence of its own. A CLOSE against a
  `[fail]`, an `[unverifiable]` or an unevidenced `[unjudgeable]` entry is refused. Triage and the
  planner ask for an observable form of an after-merge item, and items already held this way are
  re-evaluated once at startup.
- A wait on an issue in the fleet's own repo is met only once the running poller has the commits that
  deliver it, so an item waiting on a fleet gap is not run again before the restart brings the fix in.
- `init` and `setup` save the new App's private key and webhook secret before looking up the bot user
  id, so a failed lookup no longer loses them. The error names the App and its settings page. `init`
  also stops before creating an App when a key or secret file is already there.
- A truncated or malformed GitHub response during `init` or `setup` is reported as a failed request,
  with the same instructions as any other failure, instead of escaping as a raw `http.client` exception.
- An installed wheel can import the poller: `webhook` ships as a package, so `biffo-fleet run` and the
  delivery-log check in `doctor` no longer fail with `No module named 'webhook'`.
- A GitHub user account named after the App slug is no longer trusted as the fleet, in comments, issues
  or PR authorship. Comments are read from the REST API, which carries the author's type and id.
- The closer is no longer told to count a "dependents released to verify" comment, from any author, as
  evidence for closing an issue. Nothing writes that comment.
- An issue opened by anyone else no longer passes for the fleet's own earlier filing. The merged red
  check, remaining-scope fork, capability gap and template routing lookups take a marker only from the
  fleet's issues; a matching title, or an issue naming the same template paths, also from an owner's.
- An owner-only issue (its body says there is no code to build and not to dispatch an implementer) goes
  to `needs-human` instead of being triaged as ready and implemented.
- A lost runner under a gate job no longer sends the builder after the pull request: a required check
  that failed after the lost job in the same run is not counted as the change's, and the lost job is
  re-run with it.
- A stranger's issue no longer counts in the remaining list-and-match lookups (the edge deploy failure,
  core staleness and plugin resync titles, an item covering a missing input, an issue naming a release
  tag): each accepts only the fleet's issues or an owner's.

## [0.1.0]

First public release: the issue -> triage -> implement -> PR -> review -> merge -> verify -> close loop,
the `biffo-fleet` command (`run`, `init`, `doctor`, `onboard`, `service install`), the Terraform ingress
module, the extension interface with the optional `biffo` extension, and the documentation site.
