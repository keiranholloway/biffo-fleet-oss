# Security policy

biffo-fleet is provided as is, with no support and no maintenance commitment. No response to a
report and no fix is guaranteed, for any release or branch.

## Reporting a vulnerability

Please do **not** open a public issue for a security problem. Use GitHub's private vulnerability
reporting on this repository (Security tab -> "Report a vulnerability"). Include what you found,
how to reproduce it, and the impact you expect.

## Scope and what to know

biffo-fleet runs language-model agents **unconfined on the host** in v1; run it on a dedicated
machine and Unix user. That is a documented property, not a vulnerability, but a way around the
controls described in the [security model](docs/security/index.md) is. In scope, for example:

- processing a delivery for a repo that is not enabled, or with an unverified signature;
- an agent or issue author causing a mutating GitHub action the deterministic steps would refuse;
- leaking the App key, webhook secret or a per-owner credential to an agent that should not have it.
