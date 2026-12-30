# Webhook ingestion

Receives GitHub webhook deliveries and forwards them into SQS, without ever opening an
inbound channel on any machine this fleet actually runs work on. No GitHub Actions runners,
no tunnel, no exposed port on the workstation.

GitHub → API Gateway (HTTP API) → Lambda (`forward.py`) → SQS queue
`biffo-fleet-prosecutor-events`. The workstation-side consumer (not yet built) long-polls
that queue — an outbound-only connection it initiates, checked continuously, so pickup is
near-instant without the workstation ever accepting inbound traffic.

## Why the signature isn't verified here

`forward.py` forwards the GitHub signature header into SQS as a message attribute but
deliberately does not verify it. Verification happens where the payload is actually acted
on (the workstation consumer), not here — a bug in this Lambda can drop or misroute a
delivery, but can never let an unverified payload trigger real work.

## Deployed (owner's AWS account, eu-west-1)

- SQS queue: `biffo-fleet-prosecutor-events`
- IAM role: `biffo-fleet-webhook-forwarder` (least-privilege: `sqs:SendMessage` on the
  one queue above, plus basic CloudWatch Logs write)
- Lambda: `biffo-fleet-webhook-forwarder`
- API Gateway HTTP API: `biffo-fleet-webhook`, endpoint
  `https://<api-id>.execute-api.<region>.amazonaws.com` (the real value is `[aws] ingress_url` in the operator config)

Verified end to end with a real HTTPS request (not just a direct Lambda invoke): `curl` →
API Gateway → Lambda → a real message landing in SQS, confirmed independently via
`aws sqs receive-message`, not just trusting the 202 response.

One real bug found and fixed during setup: `apigatewayv2 create-api --target` wires the
route and integration but does **not** add the Lambda resource policy permission API
Gateway needs to actually invoke it — every request 500'd until `lambda add-permission`
was run by hand. Worth knowing if this ever needs recreating.

## Status: proven live, multi-repo

One shared queue/Lambda/API Gateway behind every onboarded repo's own webhook —
`enabled-repos.txt` is the actual authority on which repos are acted on (`consumer/repos.py`
refuses anything not listed there even if a webhook somehow delivers for it), so having a
webhook configured is necessary but not sufficient on its own.

Configured (`issues` + `pull_request` events originally, `config[url]` above, same shared secret; every hook must ALSO subscribe to `push` -- `consumer/poll.py`'s `handle_push_message` re-checks open PRs for conflicts when the base branch moves and is never reached otherwise; see `.claude/skills/onboard_repo/SKILL.md` for the full event list),
confirmed via each hook's own `last_response.code: 202`:

- every repo in the fleet's enabled-repos list

Creating a hook needs *admin* permission on that specific repo — a PAT's `admin:repo_hook`
scope alone isn't enough if the authenticated account itself only has push/write access
(e.g. a token that authenticates as a collaborator
identity with `push: true, admin: false`). These were created using
the owner's own already-logged-in `gh` session instead, one time, rather than granting the
bot identity standing admin rights across every onboarded repo.

Confirmed end to end on real PRs, not simulated: signature verified, checkout, scoped
prosecution, correct verdict, comment posted, and now a merge/hold decision acted on — see
`consumer/decide.py` and `consumer/closure.py`.

Known gaps, still open: no concurrency handling for overlapping events on the same PR (see
`consumer/README.md`), and no retry when a SURVIVES merge fails only because a required
check is still pending (`blocked-checks` — see `consumer/decide.py`'s
`merge_block_reason()`) — that needs the consumer to also handle `check_suite`/`status`
events, not just `pull_request`, and is planned but not built.

## Required events: `push`

Every enabled repo's webhook must subscribe to `push` in addition to its other events (the
full list is in `.claude/skills/onboard_repo/SKILL.md`). PATCHing `events[]` replaces the
whole list, so add to an existing hook with `add_events[]`:

```
gh api repos/OWNER/REPO/hooks/ID -X PATCH \
  -f 'add_events[]=push'
```

Find `ID` with `gh api repos/OWNER/REPO/hooks --jq '.[] | {id, url: .config.url, events}'`.
Needs admin on the repo: the fleet bot is not a repo admin, so this is a one-time **owner**
step (owner session) for all 22 fleet webhooks.

The edge rule (`rules.py`) forwards only default-branch pushes (not deletions, not
other refs), so subscribing to `push` does not flood the queue.

### Confirm after the owner step

1. Each hook lists `push`: `gh api repos/OWNER/REPO/hooks --jq '.[].events'`.
2. A default-branch push reaches `handle_push_message`: look for the message on the queue
   (`aws sqs receive-message`) or in the consumer poll log.
3. A feature-branch push is dropped at the edge: the forwarder Lambda log
   (`/aws/lambda/biffo-fleet-webhook-forwarder`) shows `edge: dropped push/refs/heads/...`.
4. Open PRs that conflict with the moved base resolve with no human action (poll logs
   show "CONFLICTING ... dispatching rebaser", then the builder handoff).

Status: `push` is subscribed on all 22 fleet webhooks (now check_suite,
issues, issue_comment, pull_request, push, workflow_run), applied after the edge rule went
live. GitHub delivered default-branch pushes (accepted 202) and the edge dropped feature-branch
pushes and deletions (`edge: dropped push/refs/heads/fleet/issue-225`, `push/deleted`).
`handle_push_message` logs nothing when no open PR conflicts, so it now logs
`push to <default>: re-checked N open PRs` on every handled push; use that line to confirm
consumer handling.
