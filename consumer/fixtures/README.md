# consumer/fixtures

Every file here is **synthetic**. None is a capture of a real timeline, log, pull request or branch-protection response. Each keeps the shape and the fields the code reads, with neutral invented content: repo `example-org/example-repo` (and `example-org/example-other-repo` where a test needs a second one), made-up titles and bodies, made-up logins, and timestamps in 2024. Log lines are invented but still contain the strings the code parses (`waiting on`, `re-dispatched: SURVIVES`, `check_suite at <sha>` and so on).

Commit SHAs, delivery ids and node ids are random-looking placeholders. Numeric ids and issue numbers are arbitrary. The file names keep their original prefixes so tests and notes can still refer to them.

## What each fixture models

| File | Models |
|---|---|
| `crm760_check_suite_deliveries.json` | Three `check_suite` webhook deliveries for one head commit, oldest first, with headers and response bodies removed |
| `crm760_consumer_log.log` | Poller log lines for one PR: an issue-state transition to waiting, then three check-suite deliveries that re-check no waiters |
| `crm760_closed_consumer_log.log` | One poller log line for a closed PR that re-dispatches two waiters, both `SURVIVES` |
| `crm_8d13dbc_check_runs.json` | The check-runs list for one commit |
| `crm_339202e7_check_suites.json`, `crm_339202e7_check_runs.json` | The check-suites and check-runs lists for another commit |
| `crm760_pr_view.json` | `gh pr view --json statusCheckRollup,headRefOid,baseRefName,labels,state` for a merged PR |
| `crm_dev_branch_protection.json` | Branch protection for a `dev` branch: strict required status checks with app ids |
| `bp224_pr_view.json`, `tp1526_pr_view.json`, `tp1529_pr_view.json` | `gh pr view` output for PRs with check rollups, labels and reviews |
| `*_verdict.json` (`bp224`, `crm760`, `crm774`, `crm775`, `tp1526`, `tp1529`) | Stored verdict records: `diff`, `head`, `token`, `full_text` |
| `fleet511_timeline.json`, `fleet512_timeline.json` | Issue timelines with labels, comments, cross-references and a close |
| `fleet511_issue_view.json` | `gh issue view --json labels,state` for one open issue carrying one label |
| `crm{760,763,774,775}_timeline.json` | Issue timelines: commits, bot comments carrying verdicts, label events, cross-references |
| `crm763_turn_waits_consumer_log.log` | A long poller log in which one PR waits on another and is re-dispatched when the wait is met |
| `tp1526_compare.json`, `tp1529_compare.json` | `compare/dev...<head>` results: `status`, `ahead_by`, `behind_by`, commits and files, no patches |
| `tp1529_timeline.json` | The timeline of a PR with commits, comments and label events |
| `bp275_issue.json`, `tp1586_issue.json` | Title and body of a core-staleness issue in two different repos, as the staleness report files them |
| `bp275_failure_comment.txt` | The "template-ownership routing failed" escalation comment |
| `bp266_routing_comment.txt` | The comment recording that a change was routed upstream to the template repo |
| `bp275_commit_message.txt` | The upgrade commit message, with the `biffo:carries-template-prs` marker |
| `tp1584_pr_list.json` | One `gh pr list` row for an open core-upgrade PR |
| `biffo_template_deploy_app.yml` | A compact multi-environment deploy workflow: dev, staging and prod jobs in one file, target chosen by the `environment` dispatch input |
| `test-estate-config.toml` | The estate config that tests load through `consumer/_testing.py` |
| `setup/*.golden` | Golden output for the setup commands |
