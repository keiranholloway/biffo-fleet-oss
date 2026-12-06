# The extension API

An extension adds behaviour the core does not carry, without the core importing it. The shipped
`biffo` extension ([example](biffo.md)) is the model.

## How it works

- An extension is a subclass of `consumer.extensions.Extension` that overrides only the hooks it
  provides. Every hook has a neutral default.
- Register it in `consumer.extensions.AVAILABLE` as `name -> "module:Class"`.
- The operator enables it by name: `[extensions] enabled = ["name"]`. An unknown name is a config
  error. A disabled extension's modules are never imported.
- Core code calls only the module-level functions in `consumer.extensions`, which fold the hooks of
  every enabled extension. With none enabled they return the neutral answer.

Keep an extension's own modules under `consumer/extensions/<name>/`, nothing outside that package
importing them.

## Hooks

| Group | Hook | Purpose |
|---|---|---|
| Issue classifiers | `classify_issue(repo, title, body)` | A kind string for an issue needing special handling, else `None`. |
| | `wait_before_implement(kind, repo, number)` | An outcome when the classified issue must wait instead of being implemented. |
| | `run_classified(kind, workdir, repo, default_branch, owner_text, result, timeout)` | `(token, full_text, branch)` replacing the normal implementer run. |
| | `after_classified_run(kind, repo, number, token, full_text)` | An outcome when the run's result puts the issue into a wait. |
| | `triage_bounce(repo, number, body, ask, full_text)` | An outcome when a not-ready issue is sent back to its source. |
| Wait-reason providers | `wait_reason(waiter_repo, target, info)` | `(reason, needed release)` when a closed target is not yet effective for the waiter. |
| | `post_merge_met(waiter, target, info, shas)` | Whether an open post-merge target is met; `None` for no opinion. |
| | `filter_unmet(item, unmet)` | `unmet` minus targets the item's own work delivers. |
| | `wait_note(item, rec, unmet)` | A note recorded with the wait. |
| | `on_upstream_wait_met(item, rec)` | An outcome when a met upstream wait still must wait. |
| | `never_deploys(repo)` | True for a repo that never deploys. |
| | `delivery_route(repo, pr_number, sha)` | For a merged PR in a repo that never deploys: the deploy it reaches in another repo (`repo`, `workflow`, `sha`; `sha` empty until delivered), or `None`. |
| | `check_pass_repo(repo)` | Per-repo maintenance during the check pass. Never raises. |
| Ownership-guard routing | `route_owned_paths(workdir, repo, number, title)` | Route changed paths the repo does not own elsewhere. |
| | `route_refused_pr(workdir, repo, pr_number, pr_title, agent, reason, head_ref, context)` | Describe a refused push routed upstream. |
| Environment brief | `environment_brief_lines(repo)` | Extra "available in this environment" rows. |
| | `agent_env(repo, include_live_test)` | Extra environment variables for an agent. |
| | `push_env(workdir, env)` | The environment for a push, or a failure reason. |
| Agent brief | `agent_brief_additions(agent, repo)` | Text appended to an agent's brief. |

"First answer wins" hooks return the first enabled extension's non-`None` answer; `filter_unmet`,
`wait_note`, `environment_brief_lines`, `agent_env` and `agent_brief_additions` combine every
enabled extension's answer.

## Rules

- An extension may not add labels, markers, verdict tokens or other bounded vocabulary members:
  those need a bounds change like any other code.
- It must be harmless when disabled: a test should show the core suite passes and none of its code
  is reachable with it off.
- Defaults in the core must equal the behaviour with no extension.
