# Architecture

## Pieces

| Piece | Where | Role |
|---|---|---|
| Ingress | `deploy/terraform`, `webhook/` | API Gateway -> Lambda (`forward.py`) -> SQS. Forwards App-level webhooks without verifying them. |
| Poller | `consumer/poll.py` | Long-polls the queue (outbound only), verifies signatures, routes events to handlers. |
| Handlers | `consumer/*.py` | Triage, implement, prosecute (`dispatch.py`), build, rebase, close, verify, epics, waiting. |
| Runner | `consumer/runner` | Runs one agent as a `claude` subprocess with its brief and permission settings. |
| Verdicts | `verdict/`, `bin/extract_verdict.py` | Extracts the agent's `VERDICT:` token. |
| Routing | `consumer/routes.py`, `consumer/transition.py` | One table from (agent, outcome) to one transition; one writer of state. |
| Bounds | `fleet-bounds.yml`, `consumer/bounds.py` | The manifest of everything the code may express, and the guard that enforces it. |
| Config | `consumer/config.py` | The one TOML file of estate-specific values. |
| Extensions | `consumer/extensions` | Optional behaviour behind hooks. |

## Design rules

1. **GitHub is the store.** State is a label plus one fleet-record comment per item, read live
   each time. There is no second database to disagree with it.
2. **Events first.** Transitions fire on GitHub events. One bounded check pass re-evaluates only
   items that are waiting, and a liveness alarm flags silence. No sweeps of the backlog.
3. **One writer.** Every state change goes through one `transition()`.
4. **One routing table.** An agent outcome missing from it is a test failure, not a fallback.
5. **Deterministic steps do the side effects.** Agents produce text and a verdict.
6. **No loop without a budget.** A recheck that keeps failing ends in `needs-human`.
7. **Bounded vocabularies.** Growing one needs owner sign-off; see
   [ADR-0020](adr-0020.md).
8. **No inbound channel** to the machine that runs work.
