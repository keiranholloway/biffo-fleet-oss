# Changelog

All notable changes to biffo-fleet are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

A release is a `vMAJOR.MINOR.PATCH` tag whose version equals `project.version` in `pyproject.toml` and
has a section below; see `docs/operating/releasing.md`.

New entries do not go in this file: add a fragment under `changelog.d/` (see `changelog.d/README.md`).
They are gathered here at release.

## [Unreleased]

## [0.3.0]

### Added

- `fleet-metrics.json` has a top-level `unreadable` list naming the parts of the buckets (`runs`, `pauses`, `stages`,
  `usage`, `item_usage`) that could not be read in full, so a figure the fleet could not read is not taken for zero.
  An event directory that exists but cannot be listed is now counted as a failure instead of looking empty.
- Each closer run's usage record says what triggered it, from a fixed set of names, and `fleet-metrics.json` totals
  closer runs and cost by trigger (`closer_triggers`). Runs recorded before this are counted as `unknown`.
- One issue, "Fleet held items", lists every held review finding and fleet fault across the enabled repos by
  severity, and an owner approves several findings by replying there with their names (#1524).
- `[agents.readonly_extra_permissions]` opts an owner or repo into extra read-only permissions on the agents'
  token, such as `vulnerability_alerts`. Nothing is added by default. `biffo-fleet doctor` lists the ones in use and
  fails on any the App's installation does not grant.
- `doctor` lists agents' recent "could not run tests" reports as warnings, with the repo, cause, date and PR or issue
  link, whether or not `[repos] fleet` is set. A line goes when that repo's smoke command next passes, or 14 days
  after it was last reported.
- `doctor` warns when an enabled repo's `.nvmrc`, `.python-version` or `engines.node` on its base branch names a
  Node major or Python release the fleet's agents do not run, or one that is not installed, and says so when it
  could not check.
- Each poller start compares every enabled repo's declared runtimes with what the agents run and runs its
  `[smoke.commands]` command, in the background. A failed smoke command is filed as a Critical fleet fault and a
  runtime mismatch alone as a Standard one (only logged with no `[repos] fleet`), and the log ends with
  `toolchain: checked N repo(s), F fault(s)`.
- `[smoke.commands]` gives a repo a short smoke command, limited by `[smoke] timeout_seconds` (default 300). `doctor`
  checks out the base branch, installs dependencies and runs it in the environment agents get, and fails with a
  one-line cause: the missing shared library, a runtime mismatch, a failed install, a missing package manager, a
  timeout, or the exit status and last output line. None is configured by default.
- The container guide has a derived-image recipe that adds a system library and a Node major other than Debian's, says how to
  find a missing library's package and check the image with `doctor` before using it, and explains the toolchain warnings and
  faults. CI builds the recipe and checks the resulting image.
- The prosecutor, builder and implementer report tests the environment stopped from running in a
  `### Could not run tests` section (cause and command). The fleet files a Standard fault for it, one open issue per
  repo and cause, whatever the verdict, including a prosecution that goes on to merge.
- The disk headroom limit is configurable: `[agents] headroom_percent` (default 85), or
  `[agents] headroom_min_free_gb` to require free space instead of a percentage. A deferral now names the
  filesystem measured and what the operator can do; the container page says it is the data volume's.
- An issue too large for one implementer run is split by the fleet into 2 to 6 ordered issues. The original waits for
  them and is then checked against its own done-when. A part is never split again.

### Changed

- A green deploy or CI run no longer runs the closer on the same open failure issue every time. It runs once, and
  again only when the issue or the owner's input changes, a PR referencing it merges, an item it waited on closes,
  or nothing else would look at the issue (ADR-0024).
- A met closer wait is closed by code, with no closer run, when the last verdict verified every other item, each
  pending one says only what its condition checks and is read as met, and the default branch, the issue and the
  owner's input are unchanged (ADR-0022).
- **A red-check issue that is done is closed by code, with no closer run.** When the named check's latest completed run
  on the default branch passed on a commit that includes the fix, the fleet closes it through the closer's gates and
  says what it read. A cut or ambiguous check name still goes to the closer (ADR-0026).
- **A core-staleness issue that is done is closed by code, with no closer run.** When `biffo.core.json` on the default
  branch is at least the `Newest tag:` release the issue names, the fleet closes it after a merge, when its wait
  clears, or on `LOOKS_DONE` / `ALREADY_DONE`, through the closer's gates, and says what it read (ADR-0025).
- A newly opened issue goes straight to triage: the closer no longer checks first whether it is already done. One that
  is done is still closed, through triage's `LOOKS_DONE`. Owner-only items are still checked.
- An unrelated defect found while reviewing a pull request of the fleet's own repo is now filed held for the owner, with a severity, and is built only after an owner replies `Approve` on it (ADR-0021).
- A repo now has at most one open "tests could not run" fault, however agents word the cause. A new cause is added to
  it as a comment, a recorded one adds nothing, and `doctor` shows one line per repo.
- A fleet fault issue is held for the owner: it is filed at `needs-human`, never `ready`, and no agent is dispatched
  for it by any route. Fault issues still open and `ready` are relabelled when the poller starts, and the liveness
  report no longer lists them as unclaimed or as stuck (ADR-0021 §7).
- Review-filed issues get one automatic round in every repo. What a review of a review-filed issue's PR files, or
  appends, is held for the owner (`needs-human`) until an owner replies `Approve`. Each issue records its round.
- `doctor` warns when `[repos] fleet` is empty, and `setup`, which runs it, says where fleet faults go: an item a fault
  stops goes to `needs-human`, and any other fault is only written to the log.

### Fixed

- **Ready issues no longer wait for every waiting re-check after a pause.** When a usage-limit pause ends, the `ready`
  hand-off runs side by side with the `waiting` re-check, as at startup. The 15-minute check pass likewise runs its
  deferred hand-offs before its re-checks, not after them.
- **Two ADRs no longer share the number 0022.** "No closer run starts because an issue was opened" is now ADR-0023;
  ADR-0022 is the record on settling a met wait by code. A test fails on a duplicate ADR number.
- A met closer wait on the standard post-merge line, "CI on `main` is green for the merge commit", is now closed by
  code when its condition is on the default branch and the delivering PR's merge commit (ADR-0022).
- The check pass no longer has the decider write an owner checklist for a held fleet fault whose body reads as an owner
  action, and the epic planner no longer runs on a fault by any route.
- `Environment=` and `ExecStart=` in the poller unit and its drop-ins are now read more as systemd reads them: only
  under `[Service]`, and with comment lines dropped before continued lines are joined, so `doctor` and smoke runs no
  longer report a `PATH` systemd would not apply.
- The poller unit's systemd drop-ins are now applied over it, so `doctor`, the start-up checks and smoke runs search
  the `PATH` the poller really has, and `setup` sees a `QUEUE_URL` or `ExecStart` that a drop-in sets. A tool found
  on that `PATH` also runs `--version` with it.
- A "tests could not run" cause ending in a lone "." (such as `` docker is missing for `docker build .`. ``) is no
  longer added to the fault again on each repeat.
- In the fleet's own repo, a met wait can now be closed by code: a pending item that self-verification cannot judge, such as "CI on `main` is green for the merge commit", no longer stops the closer's checked facts being recorded (ADR-0022).
- At start, an open fleet fault or unapproved review finding with no state label (filed by hand, or whose label write failed) is now given `needs-human` as a `ready` one is, in the fleet repo and every enabled repo, so the `needs-human` query names what the held list does.
- The one automatic round of review-filed issues is no longer reset by splitting the work off: an epic milestone or an
  issue the fleet filed in another repo is followed back to its source (`Part of #N`, `Filed from owner/repo#N`).
- A poller unit with another name than `biffo-fleet-poller.service` is now found, so `doctor` and the start-up
  checks search the agents' `PATH`, and `setup` does not add a second poller beside it. `doctor` has a new
  `agent-path` line saying which unit the `PATH` came from or that none was found, and warning when the poller's
  `PATH` cannot be told.
- The runtime check compares a repo managed by `uv` (one with a `uv.lock`) with the Python `uv` would choose for it, not with `python3`, so it no longer reports a mismatch for a version `uv` has installed (#1525).
- A state label missing on a repo now draws one warning per item and label, not one on every retry of the write (liveness scan, startup recovery, interrupted implementer). A failed label write also no longer adds a repeated comment from a parked wait, an owner-action checklist or a withdrawn decision: each is posted once the label is written.
- The title of a failed smoke command's fleet fault no longer loses its cause to truncation: the missing library,
  module or tool, or that it timed out, comes ahead of the repo name and the fixed wording. The install command is
  shortened, and digits in module and command names are kept. Issues open under earlier titles are reused.
- The fleet fault title of a failed smoke command now keeps a missing Python or Node module's name beside the repo,
  and words other causes more briefly. A `require()` of a missing Node package no longer reports a "Require stack"
  file path as its cause.
- A PR waiting to have its CodeQL results read again keeps the prosecutor's `UNVERIFIED` verdict for its head,
  as the other waits that do not depend on the verdict do. A decision that is deferred (an unreadable record, a
  usage limit) or whose merge retry could not be recorded keeps it too. No second prosecutor session is started.
- A failing state-label write no longer adds a false "Re-queued as `ready`" comment on every liveness scan: the release comment (liveness scan and startup), the interrupted-implementer comment and triage's EPIC comment are posted only after the label is written. The closer's gap list, which must be posted first, now says "to be re-queued".
- A PR waiting for its review no longer runs a new prosecutor session at each re-check when its verdict is
  `UNVERIFIED`: the verdict already given for that head is reused. The same applies to the retry of a failed merge and
  the retry of an unreadable diff.
- A failed release of an unheld claim no longer restarts its grace period, so with `[agents] claim_grace_minutes` above the 15-minute scan interval the liveness scan keeps reporting it instead of saying `nothing stuck`.
- A PR whose required review has not arrived yet now waits for it and merges once it is approved, instead of going
  straight to `needs-human`. The reviews are read again at each check pass; after `[pr.review_wait_minutes]`
  (default 30, `0` to ask at once) with no approval, you are asked, and told that no review has arrived.
- Work directories left by a process that no longer exists are removed when the poller starts (and hourly after an hour's grace), not after 24 hours; a disk-headroom deferral lists the largest fleet-owned entries; and dependency installs count against `FLEET_MAX_CONCURRENCY`.
- The liveness scan now releases an in-progress issue that no run holds back to `ready`, as startup does, once it was claimed more than `[agents] claim_grace_minutes` ago (default 10), and reports it instead of saying `nothing stuck`.
- The closer no longer closes an issue on an unobserved item: not when its `### Pending` items are all left to items that wait on the issue, nor on a `### Verification basis` line that is not a `verified:` bullet. A later owner comment now answers owner-only remaining scope only if it picks an option or states a decision.
- The closer no longer closes an issue on items it could not observe or took from the PR's own claims (it records each done-when item's basis, and such a `CLOSE` becomes `UNVERIFIED`), nor while a `SURVIVES-INCOMPLETE` PR's owner-only remaining scope is unanswered and no open item carries it.
- `doctor` no longer crashes when the record of "could not run tests" reports holds an unpaired surrogate; the character is shown as `?`.
- A smoke command failure or failed install no longer quotes what the package manager or Node prints after the
  failure (npm usage, advice and lifecycle-error lines, pnpm and yarn footers, Node stack frames and version): the
  cause names the line that says what failed.
- The implementer brief now says a plugin reconciles the state it seeds in Core on startup, and how to report it: an
  absolute `status_url` in `biffo.plugin.json` and `report_reconciled()` only after every step succeeds; the shared
  plugin host serves the endpoint. The builder brief carries the same section.
- Workflow `branches`, `tags` and `paths` filters now read `[]`, `+`, `?` and `\` as GitHub does:
  `v[0-9]+.*` matches `v1.2`, and `*.jsx?` matches `page.js`. Before, such a workflow could be taken as not
  running when GitHub would start it.
- A workflow path filter with `**/` now matches no directory as well as some, as GitHub does: `**/*.tf`
  matches `main.tf`. Before, such a deploy could be taken as not running for a change it does run for.
- A wait on a public repo whose owner has no App installation (an upstream dependency's release, issue or PR) is now checked, with a read-only installation token, instead of going to `needs-human` as unevaluable. Writes there are still refused.
- A failed plugin delivery now names each vendoring instance whose deploy failed, instead of saying the deploy failed
  in the plugin repo.
- A plugin item whose vendoring instance's deploy failed now waits while an open `deploy-failure` issue on that
  instance covers it, as an instance-repo item does; it is routed as a failed deploy when a failed instance has none.
- A requested change is sent to the builder even after the head has moved on without it (a base update, a CI fix,
  a rebase). The PR waits for the reviewer only once the builder has been sent with that review, and after 24 hours
  without a new one the owner is asked to resolve it.
- A PR with a `CHANGES_REQUESTED` review is sent back to the builder with the review's findings, instead of being
  escalated to a person to approve. The verdict comment says changes are requested, and when the rework does not
  succeed the owner is asked to resolve the review. A PR with no review yet still goes to a person, and is picked up within 15 minutes if changes are then requested.
  A PR waiting for bounds sign-off is picked up too when changes are requested.
- A pull request with a request for changes is no longer merged where no review is required, or put to a person on an `UNVERIFIED` verdict: the builder reworks it. A review that arrives after an ask keeps the builder attempts already spent, so a used-up budget asks you to resolve the review.
- A split is no longer changed silently by a line inside a part's own text. An unfenced `VERDICT:` line in a part refuses the split with the reason, and a `### Part` or other block header quoted in a fenced code block starts no block. A `VERDICT:` line no longer cuts an out-of-scope blocker short.
- A `#` comment inside a fenced code block no longer cuts off a split part, or the other blocks the fleet reads from an agent's message that end at a heading. A split with a heading that would cut a part short is refused with the reason, so it is retried.
- A block header such as `### Part` quoted inside a fenced code block no longer splits the block around it or adds one of its own. A split whose code block fences do not pair up around a `### Part` line is refused with the reason.
- A PR body no longer repeats the implementer's `<pr-body>` block, `### PR title` section or instances list when its
  whole message is pasted in, and no closing keyword in a fleet PR's title or body stays live.
- The host-resource fault is titled after the work root's filesystem, which the headroom guard measures, not `/tmp`.
  An issue already open under the old title is reused. A deferred attempt now reads `disk headroom`, not `tmp headroom`.
- A PR waiting on code scanning is re-checked when a check suite on its head completes, so it merges as soon as the CodeQL analysis is in instead of at the next timed check pass.
- PRs the fleet opens follow the target repo's conventions. The commit and squash-merge subject are the PR title (not
  `feat: implement #N`), and a title that already has a Conventional Commit prefix no longer gets a second `feat:`.
  A repo's PR template is filled in by the implementer and used as the PR body, and a repo with a `CONTRIBUTING.md`
  gets the title written to it. New config tables `[pr.title_format]` and `[pr.template]` override both per repo.
- A dispatch no longer mints a read-only token for an owner with no enabled repo (such as an `[owners]` login the App is
  not installed on), which reported a fleet fault although dispatch worked.
- A dispatch deferred for lack of disk headroom (or a drain) no longer strands its issue: a claim held for it goes back to
  `ready`, and a deferred hand-off is run again by the 15-minute check pass once an agent may start.
- An intake that fails with an error (a failed clone, for one) is no longer dropped: it is recorded and run again by the
  15-minute check pass. Any other message dropped on an error now logs the step that runs it again.
- A package manager (`npm`, `pnpm`, `yarn`, `npx`) that is not installed where the fleet runs is now named in a fleet
  fault comment on the issue or PR, and the work is kept and tried again, instead of an unhandled `[Errno 2]` that
  dropped the event. The container docs have a `FROM biffo-fleet` recipe for Node, `make` and `uv`.
- `apt-get update` no longer fails with `Release file ... is expired` in images built from the container image: its
  Debian snapshot sources set `Check-Valid-Until: no`. The "Extra tools" recipe passes the same option to apt, so it
  also builds on images up to 0.2.1.
- `setup` and `init` no longer stall on the App-manifest callback when another connection to the port sends nothing, such as a browser's pre-connection; the pasted address also finishes the run then.
- With no `[repos] fleet` set, a fleet fault on an item whose fleet record cannot be parsed now reaches `needs-human`
  with its cause in a comment, posted once; the record is left as it is. A fault that cannot be parked has its cause
  logged.
- Three ordinary situations no longer land on the "own bookkeeping" fleet fault: a template change whose core upgrade
  has nothing to deploy no longer needs a deploy run of its own; an item whose deploy failed waits for a later deploy
  while an open `deploy-failure` issue is on it, and is routed as a failed deploy when none is; and a PR sent back after
  its builder's fixes until the budget was spent is reported as a failing PR.
- The search for the deploy that carries a change no longer gives up once more commits have merged after that change.
- With the `biffo` extension, an issue whose template-owned changes are already in the template (a core upgrade under
  any title) waits on the repo's core upgrade, instead of failing with "patch does not apply".
- A live check run after a merge now marks its verification record "Core-side state unverified" for a plugin that reports no reconcile, and a plugin with no successful reconcile yet is waited on instead of being treated as an unreadable status.

## [0.2.1]

### Added

- A guide to installing the fleet for a repo in a GitHub organisation, which a person or a coding agent can follow (`docs/operating/organisation.md`).

### Fixed

- The organisation install guide says what version 0.2.0 cannot report when no fleet repo is set.
- With no `repos.fleet` set, a deploy or CI failure diagnosis that ends twice without a verdict is logged and finished,
  no longer deferred and run again on every redelivery.
- With no `[repos] fleet` set, the liveness scan no longer fails: each enabled repo gets a report of its own stuck items, the lost-login and other install-wide notices go to one enabled repo (a private one first), and an item that hits a fleet fault goes to `needs-human` with its cause.

## [0.2.0]

### Added

- `fleet-metrics.json` buckets carry `item_usage`: for each issue or PR, the runs of each agent by outcome (verdict, no verdict, interrupted, retried) and their cost, so the dashboard can show the costliest issues and the spend on runs that produced nothing. The fleet tags each agent run with its item and a run id when it starts it (`BIFFO_RUN_REPO`, `BIFFO_RUN_NUMBER`, `BIFFO_RUN_ID`), and the usage record and the `run` event carry them; a run with no item, or one recorded before this, is left out of `item_usage` and still counts in `usage`. Only repo names, numbers and costs are published; no titles.
- With `[aws] dashboard_bucket` set, the poller publishes `fleet-metrics.json` to that bucket once an hour: hourly buckets over the last 30 days of agent runs by agent and outcome (verdict, no verdict, interrupted, retried), Claude usage-limit and GitHub rate-limit pauses, the stages items passed (triaged, waiting started and ended, claimed, PR opened, merged, closed) and cost and tokens by agent and model. It reads nothing from GitHub, holds only repo names and issue and PR numbers, and a failed upload or unreadable record never stops the poller or the next hour's file. The Terraform grant covers the new key.
- The install, container, working-with-the-fleet and security pages document label-only intake, and the config reference states the pull request and failed-run rule.
- With `[intake] label` set, every issue the fleet files itself in an enabled repo carries that label.
- `[intake] label`: `setup` asks for it (or takes `--intake-label`), `setup` and `onboard` create it in each enabled repo, and `doctor` reports it when missing.
- Every agent run appends one JSON line (UTC time, agent, models, cost, tokens, turns, duration, error) to a usage log under the fleet's state directory (`[paths] usage_log` overrides it). A run with no output or non-JSON output gets a record marked `has_usage: false`. Recording never fails or delays the run.

### Changed

- Re-reading an issue or its comments that has not changed no longer uses the GitHub App's hourly rate limit: the read is sent with the ETag of the last answer and GitHub's 304 reply hands back the stored answer, so an item is read in full once per change instead of once per step.
- biffo-fleet needs Python 3.13 or later (was 3.11), matching the container image; CI tests 3.13 and 3.14 only.
- CI runs one Python version on pull requests (3.13), and both 3.13 and 3.14 on pushes to main. The Terraform checks run only when `deploy/` changes, and the build, export, quickstart and docs checks run in one `package` job, so each CI run starts fewer runners.
- A fault in the fleet itself is filed as `FLEET FAULT (<severity>): ...` instead of `CAPABILITY: ...`, graded Critical, High, Standard or Low (ADR-0021). A repeat of the same fault lands on the open issue whatever severity the owner has given it.
- With `[intake] label` set, the fleet works a pull request only if it opened it or the pull request carries the label: a person's unlabelled pull request is never reviewed, pushed to, rebased, commented on, labelled or merged, its merge closes and files nothing, and it holds up nobody in the merge order. A failed CI or deploy run is diagnosed only when its commit came from a pull request the fleet handles.
- With `[intake] label` set, the fleet works only issues that carry it: an unlabelled issue is never acted on, `ready` alone no longer starts work, and adding the label (by someone with write access) triages the issue. With the AWS edge, set the new Terraform variable `intake_label` and re-apply.
- The poller writes `fleet-metrics.json` to its state directory every hour whether or not `[aws] dashboard_bucket` is set; it is uploaded only when one is.

### Fixed

- A verifier run that ends with an extra line after its verification record (such as `VERDICT: fail`) is no longer counted as a run without a verdict: the record is read up to its last result line.
- A `### Blocked by` condition the verifier names beside its verification record is no longer dropped: it is posted with the record and given to the closer, and when the closer cannot verify the issue, the issue waits on it (a `gap:` is filed) and the closer runs again once it is met. The same now applies to a condition the closer names with `UNVERIFIED`, which a timed re-check used to take the place of.
- An issue reference that names no existing issue no longer stops an approved epic from filing its milestones: the newer wording of GitHub's not-found reply ("Could not resolve to an issue or pull request") is now read as "no such issue", not as a failed read.
- A GitHub rate limit now pauses the fleet until GitHub's reset time, the way a Claude usage limit already does. Before, the fleet treated each rate-limited `gh` call as an ordinary failed read. It used up item retries, left items with no state and filed fleet faults that only the reset could clear. While the pause holds, the fleet tries no reads, handles no messages, starts no agents and skips the check pass. It counts no retries and files no faults. After the reset, the work that was cut short runs again.
- A decider run that writes a complete proposal (option blocks, a `No proposal:` line or an owner checklist) but leaves off its final `VERDICT: OPTIONS` line is no longer discarded as a run without a verdict.
- Two approvals of an epic plan handled at the same moment no longer file its milestones twice: the approval now runs under one lease per epic.
- The intake route table test now fails when the intake-label check is removed from any route, including a body edit and the re-triage of a parked issue. It did not before.
- An agent is less likely to be OOM-killed at its 4G memory cap by running Node installs or test suites side by side. Every agent is told the cap and to run at most two heavy jobs at a time; every agent run caps vitest at 2 workers (a lower value is kept); and `bin/tmp_guard.py` refuses a loop that backgrounds heavy jobs with no limit, or more than two backgrounded side by side.
- The post-merge step of a waiting issue runs on that issue, not on the one its PR names, so duplicate issues waiting on one PR are each judged and cleared.
- No closer or verifier starts on a closed issue.
- A post-merge step that leaves the wait unchanged is charged to the recheck budget.
- An item already waiting on a no-verdict gap no longer comments on the gap or itself on each pass.
- A lost Claude login (expired, missing or a rejected API key) is now a fleet-wide pause, not a run with no verdict: no attempt is charged, the owner gets one issue naming `claude auth login`, the status, the liveness report and `biffo-fleet doctor` show it, and the work runs again once Claude authenticates.
- Items of one instance that need a core release, checked at once, now file one core-staleness issue and all wait on it, also while the issue search does not show it yet. Routed biffo-template issues and red-check issues are no longer filed twice by concurrent runs.
- A deny-listed identifier now fails the `unit-suite` CI job, not only `package`, so where `unit-suite` is a
  required check it blocks the merge.
- A plan's shared preamble no longer counts as a milestone's own text when the fleet looks for an open item that covers a missing input, carries a release, or already names a set of template paths. So an item is no longer made to wait on a milestone only because of the instructions every milestone carries.
- The last milestone issue of a fleet-posted plan no longer includes the planner's `VERDICT:` line and footer.
- Milestone issues now carry what the epic's plan says above its first milestone, quoted and apart from the
  milestone's own text, so an instruction written once for all milestones reaches each of them.
- `biffo-fleet onboard` now refuses a repository the GitHub App's installation does not include, and the
  `onboard_repo` skill checks for this. The webhook commands in that skill and in `webhook/README.md` now
  subscribe `push` and no longer drop other events from an existing hook.
- An agent can no longer start more pytest-xdist workers than its 4G memory cap fits. The PreToolUse hook every agent runs (`bin/tmp_guard.py`) now refuses a Bash command running pytest with `-n`/`--numprocesses` set to `auto`, `logical` or more than 4, however it is wrapped (`env -i`, `timeout`, `uv run`, `bash -c`, `PYTEST_ADDOPTS`), and tells the agent to use `-n 4` or fewer. #1333's environment cap only covered `-n auto` while the environment survived.
- An agent running a repo's tests with `pytest -n auto` is no longer OOM-killed at its 4G memory cap. Every agent run (and every repo hook run the poller starts) now has `PYTEST_XDIST_AUTO_NUM_WORKERS=4`, so `-n auto` starts 4 xdist workers instead of one per core; a lower value already set is kept.
- An agent no longer sleeps past its own kill time waiting for a scheduled run. Every agent run is told its deadline (the moment its timeout kills it) and to keep any wait at least two minutes clear of it. A verifier waiting on something not due yet names `check(time_reached, <ISO-8601 time>)` in its `### Blocked by` block, and the check pass runs it again once that time has passed (at most two days ahead).
- A verifier run no longer ends without a record because it started a background watcher and ended its turn to wait for it. Every agent now runs with Claude Code's background commands switched off and is told its run is a single turn; the verifier records something that is not due yet as `unverifiable`.
- An agent run killed at its wall-clock or memory cap now leaves a usage record (no usage data, no verdict), so `python -m consumer.usage_report` counts it. The runner appends the record before it starts `claude` and completes it afterwards.
- `python -m consumer.usage_report` rejects a `--since` or `--until` value that is not a `YYYY-MM-DD` date, instead of printing wrong output with exit 0.
- Every agent run's usage record now carries its verdict token, or `no verdict`, including decider, verifier and deploy diagnosis runs and runs that produced no output.
- `setup` goes on without the owner-login check when GitHub cannot be reached, instead of stopping; the guide shows a command that corrects the saved login (the image has no text editor).
- `setup` names the new App `biffo-fleet-<login or org>` by default: `biffo-fleet` is taken on GitHub, so every install had to rename it by hand.
- The public export names its own image in the container install guide (`--public-repo`), so the first command can be pasted; the private tree keeps a `keiranholloway/biffo-fleet-oss` marker, because the owner's login may be deny-listed.

## [0.1.0]

First public release: the issue -> triage -> implement -> PR -> review -> merge -> verify -> close loop,
the `biffo-fleet` command (`run`, `init`, `setup`, `doctor`, `onboard`, `service install`), a container image as the
main install route with PyPI as the second, events from the GitHub App's delivery log with no AWS account (the
Terraform SQS ingress stays supported), the extension interface with the optional `biffo` extension, and the
documentation site.

### Added

- An owner-action item waits until the items whose code it depends on have closed, then gets a checklist worked out
  from the merged changes: a "You need to" first line, numbered steps (with a "look up X in Y" step for anything the
  fleet cannot read) and a check.
- An owner-action item at `needs-human` with no checklist on it (its post failed, or it got there another way) now
  gets one, from the 15-minute check pass or an owner comment, instead of being told to finish the steps above.
- CI follows the documented container install through `biffo-fleet setup` in the built image, with
  GitHub and Claude faked; `docs/operating/container.md` now installs with `setup`.
- With the repository variable `PUBLISH_RELEASES=true`, a version tag also publishes the container image to GHCR
  (tagged with the version, and `latest` unless a pre-release) and the package to PyPI by trusted publishing.
- The wheel carries the AWS ingress Terraform module and the forwarder's code, so the SQS route needs no clone.
- An epic closer that ends without a verdict is retried once; the epic then waits on a fleet-gap issue, and
  the closer is not run again until an input changes: a new default-branch commit, an owner comment, an edited
  body, or a closed milestone or blocker. A poller restart or a check pass is not a change.
- With `[aws] dashboard_bucket` set, the poller publishes the usage-limit pause and the 7-day hit count to
  `fleet-status.json` in that bucket; the Terraform variable `dashboard_bucket` grants the write.
- A Claude usage limit pauses every agent until it resets, instead of counting as failed work. The owner gets one
  decision issue when it keeps happening.
- `biffo-fleet setup`: one guided, resumable command that creates the App, waits for its
  installation, enables the chosen repos, creates their labels, runs `doctor` and offers the systemd
  service. It defaults to the delivery log, and works over SSH and in a container.
- `biffo-fleet service install` writes a unit with no AWS settings when the config uses the delivery
  log; `--queue-url` is then not needed.
- A container image (`Dockerfile`) that runs the fleet with the no-AWS source as a non-root user, with
  everything in one volume and self-deploy off. See `docs/operating/container.md`.
- Running without AWS: `[events] source = "delivery-log"` reads events from the App's webhook
  delivery log instead of SQS, with no `boto3` or AWS credentials. SQS stays the default.
- `biffo-fleet delivery-probe`: a read-only report on whether the App's webhook delivery log could
  replace the SQS ingress.

### Changed

- The fleet merges a pull request that touches a bounds-owned path once the owner has submitted an approving review
  on its current head. An approval of an earlier head, or by anyone else, does not count. The sign-off ask says so,
  and the 15-minute check pass picks up an approval left on a `needs-human` pull request with no comment.
- Every comment the fleet posts with `needs-human` now opens with one line naming what the owner does (`**Your action:** ...`), such as replying with an option name, approving a plan, or dealing with what is named and replying.
- A fault in the fleet's own code or environment (an exception, a push timeout, a missing file, host resources, a missing ability) no longer offers Redesign or Close, and no decider runs for it. A failed deploy of the item's change still offers options.
- A fleet record or wait target that cannot be read is now its own result, never "absent" or "no": it is tried 3
  times with a short backoff, and each failure is logged with the reader, item, `gh` exit code and first error line.
- One retry path replaces the in-memory retry lists. After `[retries] per_item` retries (default 3) the item waits
  on one reused fleet-gap issue instead of going to `needs-human`.
- Changelog entries are written as one fragment file per pull request under `changelog.d/` and gathered into
  `CHANGELOG.md` at release, so open pull requests no longer conflict there.
- CI fails a pull request that edits `CHANGELOG.md` unless it is a release: put the entry in a `changelog.d/`
  fragment.
- An epic's closer that ended without a verdict twice is not run again on unchanged inputs by a stalled-wait
  release, an owner comment or a spent timed wait either: those runs are counted like the completion check's.
- CI runs the deny-list guard on every pull request and push to `main`, from the Actions secret
  `BIFFO_FLEET_DENYLIST_CONTENT`; with the variable `DENYLIST_REQUIRED=true` a missing secret fails CI.
- The project is now licensed under the MIT License.
- Self-deploy restarts are batched: a green release waits until no agent is running, or `[self_deploy]
  restart_window_minutes` (default 60, `0` = after each merge) after the first waiting merge.

### Fixed

- The fleet no longer triages, plans or implements one of its own `CAPABILITY:` gap issues: it needs the owner's
  decision, and the implementer had been closing gaps with unrelated nearby changes, which released the stuck items to
  fail the same way and file the gap again. Such an issue is left as it is and logged; the items waiting on it, and the
  owner closing it, work as before.
- An epic closer whose first run ended without a verdict but whose single retry reached one is now judged by the
  retry's outcome. Before, the release of a stalled epic read the joined outcome as "not judged", kept the stall
  marker, and ran the closer a second time (a NOT_CLOSE result re-queued its gaps twice).
- The comment asking for a bounds sign-off now opens by telling the owner to approve the pull request on its current
  head, shows the whole ask uncollapsed, and no longer offers decision options such as Redesign. The comment for a
  missing required review likewise asks for the review, then a reply.
- The builder's view of a failed CI job now shows the log's `##[error]` lines and the lines around them. It showed
  only the end of the log, which held no error when later steps ran after the failed one, so the builder fixed
  something else until the pull request's attempt budget was spent.
- A step cut short by a deferral whose mark could not be put back at once (the item's comments were still unreadable) now puts it back before the record is next judged: a startup re-route of a `needs-human` item is no longer reported as `already re-routed`, and a closed blocker is no longer taken as used, until the 15-minute check pass has written it.
- A builder retry that changes nothing more now pushes the commit an earlier attempt could not push, instead of failing with `no real diff to commit` and losing the hook's refusal output. An unpushed commit also no longer counts as a builder run with no diff.
- A needs-human re-route, or the release of an item whose named blocker closed, that is cut short by a deferral (an unread read, a usage limit or a self-deploy drain) is no longer left marked as done: the earlier mark and a PR's state are put back, so it is tried again.
- A startup re-route of a `needs-human` item that a failed read cuts short is no longer recorded as done: re-deriving an item with no recorded cause puts back the previous re-route mark when its body, record or dependency wait cannot be read or written, so the next startup tries again.
- Redesign and Close are no longer offered, and no decider runs, when the fleet's own git step or its environment fails
  to deliver work: a resolved merge the rebaser could not push, and the builder's or implementer's `git add`,
  `git status`, `git rev-list`, `gh pr create` or classified git-step failure. A push the fleet could not make (a
  network fault, a refused or moved ref) is not parked at `needs-human`: the implementer retries it and then waits on a
  fleet gap, the builder retries it as before, and the rebaser waits on a fleet gap. A git commit or push killed while
  the poller drains for a restart is an interruption: the implementer re-queues the issue, and the builder and rebaser
  leave the message for redelivery. A commit hook, pre-push hook or repository rule that refuses the change still keeps
  the options.
- A fleet record write that does not happen is no longer taken as done. An attempt the fleet cut short or routed as its own fault stays uncharged, and a resolved rebase still counts. A wait that could not be written (including one on a blocker the implementer named) is kept on the retry path, which past its cap makes the item wait on a fleet gap; it is no longer treated as refused, and never becomes the implementer's failure. Other writes that were ignored are now kept the same way, or the step they guard does not run.
- A closer's wait that could not be written and was kept for the retry path is no longer refused as already met when the check pass replays it. It was accepted when it was made, so it is recorded and flips at the next check pass as the written wait would have, instead of parking finished work (a change delivered while the wait was kept, a dev run that succeeded) on the fleet fault gap. A new wait on a condition that is already met is still refused, and so is a kept wait refused for any other reason.
- On an epic, a verifier or decider held without a verdict stays held when an earlier closer hold named the same fleet gap: neither the completion check nor a closer run outside it treats that open gap as the closer's own ended wait, so check passes and poller restarts no longer launch the closer on every pass until an input changes or the gap closes.
- Redesign and Close are no longer offered, and no decider runs, when a step of the fleet's own fails: a check it could not evaluate for two hours, a gap list or `ready` label it could not write, a wait it could not record, an issue it could not file, a dev workflow dispatch call that failed, a resolved-but-broken tree it could not push, a branch update or CLEAN merge that failed, remaining scope it could not fork, required checks GitHub did not start for billing, and a stateless fleet capability issue others wait on. Waits that the item's own targets can never meet keep the options.
- A failed `gh` or `git` read is no longer taken as an answer in the liveness scan, the decider's default-branch read, `release` routes, running-commit ancestry checks and the owner-input readers: the step is deferred, noted or reported as `error:` instead.
- One item whose record cannot be read no longer stops the others: the `ready` hand-off dispatches the next issue,
  and the push re-check, the startup merge-order pass and the stall scan go on to their next item. A drain or a usage
  limit still stops them. The deploy and CI success checks still stop at the unreadable issue, so a redelivery does
  not re-run a paid closer on every other open failure issue.
- The CodeQL merge gate now sees a PR's alerts or does not merge it. It reads every page of open alerts; only GitHub's own "code scanning is not set up" answers mean none; any other failed read, and a head not yet fully analysed on a repo that runs CodeQL, makes the PR wait and be read again, ending on a fleet-gap issue past the retry cap.
- **Action needed:** the GitHub App now requires "Code scanning alerts: read" (`security_events`). Add it in the App's settings and accept it on every installation. Until then `doctor` reports it, the poller refuses to start on this release and a self-deploy stays on the previous one.
- The "Code scanning alerts: read" App permission (`security_events`) is no longer required to start the poller or to self-deploy; without it the CodeQL merge gate still fails closed and `doctor` still reports it. A PR whose head CodeQL has not finished analysing now waits on its timer without counting as a failed read, and only ends on the fleet-gap issue if it is still not analysed after 6 hours.
- A pull request that touches a bounds-owned path now reaches `needs-human` for the owner's sign-off when GitHub
  reports it `BLOCKED` for the missing code-owner review, instead of waiting again and again on a check suite that had
  completed.
- A pull request GitHub refuses to merge with every required check succeeded and nothing pending goes to
  `needs-human`, naming GitHub's merge state, instead of waiting on a check suite.
- On an epic with milestones, a changed input now runs a verifier or decider held without a verdict again: the completion check no longer counts the gap wait it released as an open milestone, drops it and runs the step once. Other readers of a record (open blockers, a stalled escalation, the closer's list of open milestones) no longer count it either.
- A changed input now ends the hold on an agent that got no verdict twice, for every agent: a new head or base commit, an owner comment, an edited title or body, or a closed blocker drops the wait on the fleet gap and runs the step once more. An owner comment and an edited body are acted on as they arrive; the 15-minute check pass finds the rest. A poller restart is still not a change.
- A closer's pending wait can name the event it needs: `agent_ran(<agent>, <sha>)` is met when a run of that agent
  (or `epic_closer`) ends on fleet code at or after the commit, as noted in the new run journal. The closer, planner and
  triage briefs say never to name an item as a stand-in for an event.
- When a closer's pending wait names an item whose chain of waits ends at `needs-human`, the fleet record says so
  ("ends at owner/repo#N, which needs a person").
- A closed issue's fleet record no longer keeps its wait conditions: the fleet drops them as it closes the issue.
- An implementer or builder run killed before its verdict no longer loses its work. The retry in the same checkout is
  told the changes are its own unfinished work (the rebaser's retry too) and how long it has, and the work is saved,
  uncommitted changes included, so the next dispatch starts from it instead of running out of time again.
- A failed GitHub or git read in the pipeline's remaining readers is never taken for "none" (#1165): a failed owner-reply read no longer clears the item's waits or takes the re-dispatch; a claim whose labels cannot be read is not put back to `ready` or routed blind (`recover_leaked_claims` frees it, and an unreadable repo no longer stops the loop); an unreadable open-PR listing or discard decision no longer lets an issue be built or an upgrade opened beside a PR that covers it; a merge that fails with no unmerged files is a failure, not a conflict, and an unreadable conflict list dispatches and pushes nothing; an unreadable record or deploy time no longer lets a stale `[fail]` verdict stand; and a failed dedup lookup files no red-check issue.
- A failed GitHub read in the rest of the PR pipeline is no longer taken for an answer (#1165). An unreadable label read no longer reads as "does not wait on its PR" (the post-merge step ran beside the waiting re-check) or "not waiting" (triage ran over a held issue); a PR, its title or default branch, or its labels that cannot be read no longer drop an owner's comment, and the same goes for a failed open-PR listing on a push, an unreadable PR in a conflict re-check or re-dispatch, and a PR the usage-limit resume cannot read (it is remembered again). An unreadable merge order, merge state, rollup, base distance, or a job whose log or annotations cannot be read is no longer "first in line", "no state", "none failed" or "not behind": the branch is not updated out of turn, no builder is sent, nothing is parked at `needs-human` or left waiting, and the message is redelivered. The liveness scan keeps its report open (and names what it could not scan) over a list it could not read; a wait on an ended gap is kept over a target that could not be read; the prosecutor is not handed the PR title as its claim over an issue it could not read; a claim whose labels cannot be read is not released; a PR's linked-issue owner comments and the owner's approval trailers are never read as none; and a job log that could not be read is written into the CI brief as such, not as "not found".
- The remaining low-harm readers of #1165 no longer take a failed read for "nothing there". A failed `git status`, `git rev-list`, `git diff` or `git for-each-ref` is never "no diff", "nothing ahead", "no manifest changed" or "already done"; a failed `git merge-base` is never "not an ancestor"; an unreadable hold label, open-PR symbol check, release prerequisite, CI suite, fleet record, issue label list, triage record, waiting-gap record or fix-pending target defers the step for redelivery instead of being acted on as "not held", "unresolved", "no CI running", "no earlier failure", "no longer ready" or "not pending". A referenced spec that could not be read is listed in the brief as "(could not be read)", a merged-PR check files nothing when the required checks could not be read, an unreadable resync listing is taken as a resync that may be open, an unreadable release or event state is "error:" evidence rather than "absent", the startup passes and the ready-issue hand-off say "could not read" in the log, a template change that could not be checked says so in the issue it files, and a self-deploy that cannot read its dependency diff syncs dependencies anyway.
- A failed read of a delivery, deploy, paid-run or release guard is no longer taken for an answer. An unreadable deploy-workflow listing is not "has none" (so not "delivered at merge"), an unreadable trigger filter or ancestor is not "no ancestor matches" (so never a refused or dispatched wait), `error:` delivery evidence defers the live check, a paid gate that cannot read its state starts no paid run and never writes a marker with an empty fingerprint, and the release cut keeps its wait (reads again later) over a version file, commit status, check run, tag, branch or workflow it could not read, instead of cutting or refusing.
- A failed read in the check primitives, the post-merge verification step, the deploy-failure watch, the core-upgrade and template-routing lookups, and the dev dispatch is no longer taken for an answer. A later run whose containment of the commit cannot be read no longer fails the `workflow_succeeded` wait (it is `error:` evidence, UNKNOWN, as are a failed `gh` read of an issue, PR, tag, token or workflow run); an unreadable merged PR, comment list, label list or issue defers the verification step instead of stranding the item or reading as "not an issue" or "still waiting"; unreadable comments make the fleet's self-verification post no "not yet observed" record; a deploy failure whose dedup lookup fails is redelivered instead of skipped and acked, and an unreadable open-issue list clears nothing; an unreadable core-staleness issue lookup files no second issue and escalates nothing; an unreadable template lookup or owner choice files and routes nothing, and a template bounce with an unreadable source closes nothing; and an unreadable `dev` branch, workflow file or run list defers the closer's dev dispatch instead of sending the item to needs-human or dispatching a second run.
- A failed GitHub read no longer files a duplicate (cross-repo work, a remaining-scope fork, a follow-up, an epic's milestones), posts a new decision proposal or asks again over an owner answer that may be there, re-routes a parked item over an answer, parks an item over check runs or a suite it could not read, routes a missing input again when an open item may already cover it, sends a cleared `### Pending` wait to needs-human, escalates a spent budget or a stalled waiter, closes, releases or live-verifies an item whose record, blockers or delivery it could not read, or posts a "label does not exist" comment. Each now reports "could not read" and leaves the step for redelivery, or does nothing and is read again on the next pass.
- A failed GitHub read no longer lets the fleet close an issue over an unread owner comment, re-implement an issue whose PR already merged, treat an epic as plain work, re-plan an epic, park an item as "budget spent" or "looping" despite owner progress, run an agent without the owner's latest comments, or invent a "has not moved" gap for a live instance. Each now leaves the step for redelivery.
- A fault in the fleet's own bookkeeping (a wait it could not record, a PR it left with no state, a budget spent on attempts that all succeeded) no longer asks the owner to Redesign or Close: the item waits on one reused fleet-gap issue and is released when that closes. Items already parked that way are moved at startup.
- A PR whose diff keeps failing to read is re-read a capped number of times, then waits on a fleet gap; it is still never merged on a diff that was not read.
- An item parked with no recorded cause is no longer given an invented decision: it waits on its open dependencies, or is left as it is and logged.
- A failed permission lookup no longer makes a maintainer untrusted. It is "could not read": the opened issue, or the
  body edit, is checked again on the one retry path, and the pending check is saved in the state directory
  (`pending-intake.json`) so a restart keeps it. Past the retry cap an opened issue waits on the fleet gap; an edited
  one keeps its labels and is named on the gap, then checked again once it closes. A real "no write access" answer is
  still refused.
- A failure the fleet could not record is no longer posted or labelled, and a failure whose question was cut short (a usage limit, a failed write) is asked again instead of being parked silently as a repeat. `escalate.fail()` no longer rolls back.
- An item whose record cannot be read is no longer dispatched as if it had no attempts, and an agent whose attempt cannot be charged no longer starts uncharged: the dispatch is left for the next pass or redelivery.
- An implementer that names a blocker the fleet cannot read is no longer charged with a failure: the work is put back and run again.
- The `could not read:` log line now redacts the whole of a `ghs_<appid>_<JWT>` installation token, not only the
  part before its first `.`.
- Deploy-failure and host-resource causes are no longer cut at 200 characters in the recorded and posted failure, so a
  lost record is rebuilt as the same failure. Another long cause rebuilt from its comment is recognised as a repeat too.
- The release workflow checks the tag with a Python 3.13 interpreter from `uv`, so a tag push no longer fails on a runner whose own `python3` lacks `tomllib`.
- A missing file's path is no longer cut at 200 characters in the recorded and posted failure, so two long paths on
  one item are told apart when read back from the item's comments, and a lost record is rebuilt as the same failure.
- Two missing files on one item are no longer treated as the same failure when their paths differ only by a
  trailing `-` or `:`, and the posted failure shows that character.
- An unrelated defect the prosecutor finds is added to an open issue with the same cause instead of filed
  again, one review files at most one new issue, and a failed comment read no longer files the same defects
  twice. The implementer's list of every instance of the cause is put in the PR body.
- Two missing files on one item are no longer treated as the same failure when their paths differ only in a hex-like
  part, or only after the point where a long failure identity is cut.
- A failure naming a different missing file on the same item is posted again, no longer treated as a repeat of the
  earlier one.
- A rebase that resolves a pull request's conflicts and pushes is no longer charged to its attempt budget, so a
  pull request on a busy file is not parked at `needs-human`. After `[agents] max_consecutive_rebases` (default 5)
  such rebases in a row it waits on the merge order instead.
- A re-check whose failure could not be recorded (an unreadable target, or a PR closed without merging) is run
  again by the next check pass instead of being dropped.
- An event whose handler could not read its item (so it was left for redelivery) no longer comes back every twenty
  minutes for the queue's four-day retention, about 290 deliveries, each of which may start a paid agent run first.
  The source now reports how many times it has delivered a message. From the third delivery, a failed-read deferral is
  hidden until about twelve hours after it was received instead (SQS's ceiling), so it is tried at most about eleven
  times; it is still never dropped. A delayed event is not released early
  by a drain or a usage-limit resume. Owner comments on an epic and unrecorded runs without a verdict count as failed
  reads. Self-deploy drains and usage-limit pauses are otherwise unchanged.
- A woken spent timed wait whose closer was deferred because its failure could not be recorded keeps the spent
  wait, so a later dispatch wakes it again: it was left `waiting` with no condition.
- An item deferred during a check pass no longer leaves the timer thread marked as deferred, which skipped the
  no-state check of later open PRs.
- A failure whose item's fleet record cannot be read is deferred: it is no longer taken for the first failure,
  and a usage limit can no longer erase the recorded earlier one.
- A failure cause containing `**` (a glob such as `src/**/x`, a power expression) is read back whole from the
  "Needs a person" comment: a re-route no longer posts the same decision again or rebuilds a truncated cause.
- The cause of a failure that parks an item at `needs-human` keeps its numbers in the fleet record, the log and the
  comment (it read "at the -file cap"). Numbers are still ignored when deciding whether it is the same failure again.
- A PR whose diff stays unreadable no longer runs the prosecutor every 30 minutes. Nothing is prosecuted until the
  diff reads; once the timed wait is due each check pass only reads the diff, and writes nothing while that fails, so
  the dashboard's stalled-chain view ages the wait from its start. A diff GitHub can never serve (too large, with a
  files list that is empty or at the 3,000-file cap) goes to `needs-human` (`merge DIFF_UNSERVABLE`).
- A failed PR diff read no longer parks the PR at `needs-human` (`merge DIFF_UNREADABLE`). `gh`'s exit code and
  stderr are logged, the read is retried with a short backoff, and if it still fails the PR is not merged and is
  `waiting` on a timed re-check that reads it again.
- A met PR wait is no longer released when its fleet record cannot be read: a usage limit could then leave the PR
  with no state and its wait conditions lost. It stays `waiting` and the next check pass re-checks it.
- A transient `gh` error that quotes a URL containing "404" is no longer read as a missing file, directory,
  workflow, commit or repo by a check or a wait's validation: only an HTTP status counts.
- A usage limit that cuts short a failure's recommended action no longer erases the earlier failure from the item's
  fleet record when that record could not be read at the start.
- A deferred wait step whose fleet record cannot be read while its waits are put back no longer has what it wrote
  overwritten by the record from before the step.
- A wait's next step that is deferred by a draining poller no longer loses what it wrote to the item's fleet
  record: only the waits dropped before the step are put back.
- A prosecutor re-run for a missing remaining scope that keeps ending without a verdict is retried once and then
  waits on a fleet gap: its runs are counted apart from the prosecutor's other runs.
- An agent run that ends without a verdict is retried only once even when the item's fleet record cannot be read
  back: the poller also counts these runs in memory.
- With that one retry used up, a redelivery no longer launches the agent again on the same input while the record
  stays unreadable or the wait on the fleet gap is unrecorded: the wait is recorded later, without a run.
- A fleet record that could not be read is unknown, not absent: no new record is posted over it (which dropped the
  item's waits, reason and other fields), and a `waiting` item is left as it is for the next check pass instead of
  being released or refused.
- The triage and planner briefs state the right number of verdict tokens (seven and three), and the planner's
  verdict list includes `BOUNDS_EXTENSION_NEEDED`.
- The triage and planner briefs no longer tell an unsure agent that omitting its verdict line leaves the item as it
  was. They say that the run counts as unfinished (one retry, then a wait on a fleet gap), keep omission for a run
  that could not finish, and tell a finished run to end with a verdict.
- A decider with nothing to propose (the owner has already answered, or only the fleet's own work is left) now ends
  with its verdict line and no options. It was told to write no verdict, so each such run counted as a failed one and
  the item ended up waiting on a fleet gap.
- An epic with no milestones that waits only on what its closer named now runs the closer once every check is
  met, instead of staying `waiting` for ever.
- An epic with no milestones on a timed re-check now runs its closer once the time has passed, counted like any
  other epic closer run, instead of staying `waiting` for ever.
- A checklist or decision option that mentions an ordinary hyphenated name, such as the queue
  `biffo-fleet-v2-prosecutor-events`, is no longer thrown away as naming a fleet work directory.
- An owner comment on an owner-action item that is `waiting` or at `needs-human` no longer loses a dependency
  recorded only in its wait, so its checklist is still not posted while that item is open.
- A prosecutor run that ends without a verdict (timeout, memory kill, no output, no verdict line) no longer asks a
  person anything. It is retried once, with more time where the repo's limit allows; a second one leaves the PR
  waiting on a shared fleet-gap issue.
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
- The closer, prosecutor, implementer, builder and rebaser briefs no longer say that a run which omits its verdict
  line is as if it never ran. They say that it counts as unfinished: one retry, then a wait on a fleet gap.
