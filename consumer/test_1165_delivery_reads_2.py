"""#1165 (the #997 class), part 2: a check, a verification step, a deploy-failure lookup, a core-upgrade or template-routing
lookup, or a dev dispatch whose read FAILS is never acted on as an answer. It is COULD_NOT_READ, "error:" evidence (UNKNOWN,
never `failed`), a deferral (pool.RecordUnread) or the documented safe outcome, never "absent", "failed", "none open",
"not contained", "no dev branch" or "none in flight"."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from consumer import checks, closure, deploy_gate, deploy_watch, dev_dispatch, pool, self_verify, verify
from consumer.extensions.biffo import core_upgrade, core_wait, template_routing
from consumer.reads import COULD_NOT_READ

REPO = "o/app"
FULL = "a" * 40
LATER = "b" * 40
UNREAD = subprocess.CompletedProcess([], 1, "", "gh: Bad Gateway (HTTP 502)")
GONE = subprocess.CompletedProcess([], 1, "", "gh: Not Found (HTTP 404)")
BODY = "## Done when\n- [ ] it works live on dev\n"
HEADING_ITEM = "a `### Confidence` block appears on an UNVERIFIED verdict"


def done(out="", code=0):
    return subprocess.CompletedProcess([], code, out, "")


def defers(fn) -> bool:
    try:
        fn()
    except pool.RecordUnread:
        return True
    return False


def error_evidence(result) -> bool:
    return not result["ok"] and result["evidence"].startswith("error:") and not result.get("failed")


def runs_gh(*, contained, runs_at_commit=None, later=None, default_branch="main"):
    """checks._gh for workflow_succeeded: the commit's runs, the branch's later runs, the compare, the default branch."""
    runs_at_commit = runs_at_commit if runs_at_commit is not None else [
        {"head_sha": FULL, "status": "completed", "conclusion": "failure", "head_branch": "main"}]
    later = later if later is not None else [
        {"head_sha": LATER, "status": "completed", "conclusion": "success", "head_branch": "main"}]

    def gh(args, repo, env=None):
        path = args[1]
        if "head_sha=" in path:
            return done(json.dumps({"workflow_runs": runs_at_commit}))
        if "?branch=" in path:
            return done(json.dumps({"workflow_runs": later}))
        if "/compare/" in path:
            return UNREAD if contained is None else done("ahead" if contained else "diverged")
        if path == f"repos/{REPO}":
            return UNREAD if default_branch is None else done(default_branch)
        if path.endswith("/workflows/ci.yml"):
            return done("active")
        return UNREAD
    return gh


class FailedReadTable(unittest.TestCase):
    """Each fixed reader or caller, given a read that failed, answers "could not read" in its own way."""

    def test_each_reader_and_caller_never_takes_a_failed_read_for_an_answer(self):
        cases = {}

        # 1. checks.workflow_succeeded: an unreadable containment or default branch is UNKNOWN, never `failed`
        def run(gh, sha=FULL):
            with patch("consumer.checks._gh", side_effect=gh):
                return checks.workflow_succeeded(REPO, "ci.yml", sha)

        cases["workflow_succeeded: a later run's compare unreadable is error:"] = lambda: error_evidence(
            run(runs_gh(contained=None)))
        cases["workflow_succeeded: ...and is not the evidence of a missing success"] = lambda: (
            "could not be read" in run(runs_gh(contained=None))["evidence"])
        cases["workflow_succeeded: a later success that contains it still meets it"] = lambda: run(
            runs_gh(contained=True))["ok"] is True
        cases["workflow_succeeded: a later run that does not contain it is still failed"] = lambda: (
            run(runs_gh(contained=False)).get("failed") is True)
        no_branch = [{"head_sha": FULL, "status": "completed", "conclusion": "failure"}]
        cases["workflow_succeeded: runs with no branch and an unreadable default branch is error:"] = lambda: (
            error_evidence(run(runs_gh(contained=True, runs_at_commit=no_branch, default_branch=None))))
        cases["workflow_succeeded: runs with no branch and a readable default branch is searched"] = lambda: (
            run(runs_gh(contained=True, runs_at_commit=no_branch))["ok"] is True)
        cases["workflow_succeeded: an unreadable runs listing is error:"] = lambda: error_evidence(
            run(lambda args, repo, env=None: UNREAD))
        cases["workflow_succeeded: an unreadable later-runs listing is error:"] = lambda: error_evidence(run(
            lambda args, repo, env=None: UNREAD if "?branch=" in args[1] else runs_gh(contained=True)(args, repo)))
        cases["workflow_succeeded: a 404 workflow is still unevaluable"] = lambda: run(
            lambda args, repo, env=None: GONE).get("unevaluable") is True

        def lookup_failed():
            with patch("consumer.checks.workflow_lookup", return_value=("error", "CI")):
                return error_evidence(checks.workflow_succeeded(REPO, "CI", FULL))
        cases["workflow_succeeded: a failed workflow lookup is error:"] = lookup_failed

        # 1. issue_closed, pr_merged, tag_exists: a non-404 failure is error:, a 404 is absent
        def one(fn, *args, gh):
            with patch("consumer.checks._gh", return_value=gh):
                return fn(*args)

        cases["issue_closed: a failed read is error:"] = lambda: error_evidence(one(checks.issue_closed, f"{REPO}#5", gh=UNREAD))
        cases["issue_closed: a 404 is not error:"] = lambda: not one(checks.issue_closed, f"{REPO}#5", gh=GONE)["evidence"].startswith("error:")
        cases["pr_merged: a failed read is error:"] = lambda: error_evidence(one(checks.pr_merged, f"{REPO}#5", gh=UNREAD))
        cases["pr_merged: a 404 is not error:"] = lambda: not one(checks.pr_merged, f"{REPO}#5", gh=GONE)["evidence"].startswith("error:")
        cases["tag_exists: a failed read is error:"] = lambda: error_evidence(one(checks.tag_exists, REPO, "v1", gh=UNREAD))
        cases["tag_exists: a 404 is absent, not error:"] = lambda: (
            lambda r: not r["ok"] and "absent" in r["evidence"] and not r["evidence"].startswith("error:"))(
                one(checks.tag_exists, REPO, "v1", gh=GONE))
        cases["tag_exists: present is ok"] = lambda: one(checks.tag_exists, REPO, "v1", gh=done("{}"))["ok"] is True

        def token_gh(code):
            with tempfile.TemporaryDirectory() as tmp:
                token = Path(tmp) / "token"
                token.write_text("x")
                with patch("consumer.checks.subprocess.run", return_value=subprocess.CompletedProcess([], code, "", "")):
                    return checks.token_expires_within(str(token), 7)
        cases["token_expires_within: a failed gh is error:"] = lambda: error_evidence(token_gh(1))
        cases["token_expires_within: gh answering with no header is not error:"] = lambda: not token_gh(0)["evidence"].startswith("error:")

        # 2. deploy_gate.release_after_deploy and verify.verify_from_merged_pr defer
        item = deploy_gate.Item(REPO, 5)
        cases["release_after_deploy: an unreadable merged PR defers"] = lambda: defers(
            lambda: _with_pr(None, lambda: deploy_gate.release_after_deploy(item, 9, "dev")))

        def verify_from(*, issue=None, done_=False, labels=None, flee=None):
            with patch("consumer.verify.find_referenced_issue", return_value=5), \
                 patch("consumer.verify.fetch_issue", return_value=issue if issue is not None else {"title": "t", "body": BODY}), \
                 patch("consumer.verify.already_verified", return_value=done_), \
                 patch("consumer.verify.current_issue_labels", return_value=labels), \
                 patch("consumer.verify.self_verify.is_fleet_repo", return_value=False), \
                 patch("consumer.verify.check_issue_closure", return_value="CLOSE") as closer, \
                 patch("consumer.verify.delivery_gate", return_value="held") as gate:
                try:
                    out = verify.verify_from_merged_pr(REPO, 9, "Refs #5", "dev", "x")
                except pool.RecordUnread:
                    return "deferred", closer, gate
                return out, closer, gate

        cases["verify_from_merged_pr: unreadable comments defer"] = lambda: (
            lambda r: r[0] == "deferred" and not r[1].called and not r[2].called)(verify_from(done_=None))
        cases["verify_from_merged_pr: unreadable labels defer, not 'still waiting'"] = lambda: (
            lambda r: r[0] == "deferred" and not r[1].called)(verify_from(done_="record", labels=None))
        cases["verify_from_merged_pr: readable labels without waiting skip the redelivery"] = lambda: (
            "already verified" in verify_from(done_="record", labels={"ready"})[0])
        cases["verify_from_merged_pr: readable waiting labels run the closer"] = lambda: (
            lambda r: r[1].called)(verify_from(done_="record", labels={"waiting"}))

        def issue_read(value):
            with patch("consumer.verify.find_referenced_issue", return_value=5), \
                 patch("consumer.verify.fetch_issue", return_value=value) as fetch:
                try:
                    return verify.verify_from_merged_pr(REPO, 9, "Refs #5", "dev", "x"), fetch
                except pool.RecordUnread:
                    return "deferred", fetch

        cases["verify_from_merged_pr: the issue is read strictly"] = lambda: (
            issue_read(None)[1].call_args.kwargs.get("strict") is True)
        cases["verify_from_merged_pr: an unreadable issue defers, not 'not an issue'"] = lambda: (
            issue_read(COULD_NOT_READ)[0] == "deferred")
        cases["verify_from_merged_pr: no such issue (404) is still None"] = lambda: issue_read(None)[0] is None

        # 4. self_verify: an unreadable comment listing posts no record
        def comments(data):
            with patch("consumer.self_verify._gh_json", return_value=data), \
                 patch("consumer.self_verify.env_for", return_value={}):
                return self_verify.fetch_comments_since({REPO}, "2026-01-01T00:00:00Z")

        cases["fetch_comments_since: a failed read is COULD_NOT_READ, not []"] = lambda: comments(None) is COULD_NOT_READ
        cases["fetch_comments_since: a failed repo among several is COULD_NOT_READ"] = lambda: _fetch_two_repos() is COULD_NOT_READ
        cases["fetch_comments_since: no comments is []"] = lambda: comments([[]]) == []
        cases["build_record: unreadable comments make no record"] = lambda: self_verify.build_record(
            [HEADING_ITEM], COULD_NOT_READ) is None
        cases["build_record: an item that needs no comments is still judged"] = lambda: self_verify.build_record(
            ["it works"], COULD_NOT_READ) is not None

        def self_verify_unread():
            with patch("consumer.self_verify.fetch_merged_at", return_value="2026-01-01T00:00:00Z"), \
                 patch("consumer.self_verify.fetch_comments_since", return_value=COULD_NOT_READ):
                return self_verify.self_verify([HEADING_ITEM], REPO, 9, {REPO}) is COULD_NOT_READ
        cases["self_verify: unreadable comments are COULD_NOT_READ, no 'not yet observed' record"] = self_verify_unread

        def current_record_unread():
            with patch("consumer.self_verify.fetch_closing_prs",
                       return_value=[{"number": 9, "mergedAt": "2026-01-01T00:00:00Z", "sha": FULL}]), \
                 patch("consumer.self_verify.fetch_comments_since", return_value=COULD_NOT_READ):
                return self_verify.current_record(REPO, 5, "## Done when\n- [ ] " + HEADING_ITEM + "\n", {REPO}) is None
        cases["current_record: unreadable comments make no record"] = current_record_unread

        def fleet_verify_defers():
            with patch("consumer.verify.find_referenced_issue", return_value=5), \
                 patch("consumer.verify.fetch_issue", return_value={"title": "t", "body": BODY}), \
                 patch("consumer.verify.already_verified", return_value=False), \
                 patch("consumer.verify.self_verify.is_fleet_repo", return_value=True), \
                 patch("consumer.verify.self_verify.self_verify", return_value=COULD_NOT_READ), \
                 patch("consumer.verify.post_issue_comment") as post:
                return defers(lambda: verify.verify_from_merged_pr(REPO, 9, "Refs #5", "dev", "x")) and not post.called
        cases["verify_from_merged_pr (fleet repo): unreadable comments defer and post nothing"] = fleet_verify_defers

        # 5. deploy_watch
        def watch(fn, *args, code=UNREAD):
            with patch("consumer.deploy_watch._run", return_value=code), \
                 patch("consumer.deploy_watch.env_for", return_value={}), \
                 patch("consumer.deploy_watch.rerun_lost_deploy_jobs", return_value=False), \
                 patch("consumer.deploy_watch.rerun_infra_ci_failure", return_value=False), \
                 patch("consumer.deploy_watch.checkout_pr") as checkout:
                try:
                    return fn(*args), checkout
                except pool.RecordUnread:
                    return "deferred", checkout

        cases["already_has_open_deploy_failure_issue: a failed lookup defers, is not True"] = lambda: (
            watch(deploy_watch.already_has_open_deploy_failure_issue, REPO)[0] == "deferred")
        cases["already_has_open_deploy_failure_issue: none open is False"] = lambda: (
            watch(deploy_watch.already_has_open_deploy_failure_issue, REPO, code=done(""))[0] is False)
        cases["already_has_open_deploy_failure_issue: one open is True"] = lambda: (
            watch(deploy_watch.already_has_open_deploy_failure_issue, REPO, code=done("7\n"))[0] is True)
        cases["...lookup_failed: a failed lookup defers"] = lambda: (
            watch(deploy_watch.already_has_open_deploy_failure_issue_lookup_failed, REPO)[0] == "deferred")
        cases["open_deploy_failure_issues: a failed read is COULD_NOT_READ, not []"] = lambda: (
            watch(deploy_watch.open_deploy_failure_issues, REPO)[0] is COULD_NOT_READ)
        cases["open_deploy_failure_issues: bad output is COULD_NOT_READ"] = lambda: (
            watch(deploy_watch.open_deploy_failure_issues, REPO, code=done("not json"))[0] is COULD_NOT_READ)
        cases["open_deploy_failure_issues: none open is []"] = lambda: (
            watch(deploy_watch.open_deploy_failure_issues, REPO, code=done("[]"))[0] == [])
        cases["open_ci_failure_issues: a failed read is COULD_NOT_READ, not []"] = lambda: (
            watch(deploy_watch.open_ci_failure_issues, REPO)[0] is COULD_NOT_READ)
        cases["clear_deploy_failures_on_success: a failed read defers, not 'nothing to do'"] = lambda: (
            watch(deploy_watch.clear_deploy_failures_on_success, REPO, "Deploy", 1, "u", "dev", "dev")[0] == "deferred")
        cases["clear_ci_failures_on_success: a failed read defers, not 'nothing to do'"] = lambda: (
            watch(deploy_watch.clear_ci_failures_on_success, REPO, "CI", 1, "u", "main", "main")[0] == "deferred")

        def watch_defers(fn, *args):
            out, checkout = watch(fn, *args)
            return out == "deferred" and not checkout.called
        cases["watch_deploy_failure: a failed dedup lookup is redelivered, not skipped"] = lambda: watch_defers(
            deploy_watch.watch_deploy_failure, REPO, "Deploy", 1, "u", "dev", "dev")
        cases["watch_ci_failure: a failed dedup lookup is redelivered, not skipped"] = lambda: watch_defers(
            deploy_watch.watch_ci_failure, REPO, "CI", 1, "u", "main", "main")

        # The re-run readers: one failed read of the run, its jobs, a job, its annotations or the log defers.
        evicted = {"conclusion": "failure", "run_attempt": 1, "steps": []}
        broke = {"conclusion": "failure", "run_attempt": 1, "steps": [{"name": "t", "conclusion": "failure"}]}
        failed_jobs = lambda *ids: {"jobs": [{"id": i, "conclusion": "failure"} for i in ids]}

        def rerun_case(fn, answers, log_result=None):
            """(what `fn` gave or "deferred", whether anything was re-run); `answers`: API path suffix -> JSON."""
            def api(repo, path):
                return next((v for k, v in answers.items() if path.endswith(k)), None)

            with patch("consumer.decide._api_json", side_effect=api), \
                 patch("consumer.deploy_watch._run", return_value=log_result or done("1 test failed")), \
                 patch("consumer.deploy_watch.env_for", return_value={}), \
                 patch("consumer.decide.rerun_jobs", return_value=True) as rerun_jobs:
                try:
                    out = fn(REPO, 1)
                except pool.RecordUnread:
                    out = "deferred"
                finally:
                    pool.clear_deferred()
                return out, rerun_jobs.called

        ci_rerun, deploy_rerun = deploy_watch.rerun_infra_ci_failure, deploy_watch.rerun_lost_deploy_jobs
        first_try = {"actions/runs/1": {"run_attempt": 1}}
        code_fault = {**first_try, "runs/1/jobs": failed_jobs(11), "jobs/11": broke, "11/annotations": []}
        deferred, nothing, rerun_once = ("deferred", False), (False, False), (True, True)
        for name, fn, answers, kwargs, want in (
            ("ci: an unreadable run", ci_rerun, {}, {}, deferred),
            ("ci: a second attempt is not re-run", ci_rerun, {"actions/runs/1": {"run_attempt": 2}}, {}, nothing),
            ("ci: unreadable jobs", ci_rerun, first_try, {}, deferred),
            ("ci: a jobs answer with no list", ci_rerun, {**first_try, "runs/1/jobs": {}}, {}, deferred),
            ("ci: no failed job", ci_rerun, {**first_try, "runs/1/jobs": {"jobs": []}}, {}, nothing),
            ("ci: an unreadable job", ci_rerun, {**first_try, "runs/1/jobs": failed_jobs(11)}, {}, deferred),
            ("ci: unreadable annotations", ci_rerun, {**first_try, "runs/1/jobs": failed_jobs(11), "jobs/11": evicted}, {}, deferred),
            ("ci: an unreadable failed-step log", ci_rerun, code_fault, {"log_result": UNREAD}, deferred),
            ("ci: a real code failure", ci_rerun, code_fault, {}, nothing),
            ("ci: a workspace fault", ci_rerun, code_fault, {"log_result": done("EACCES: permission denied")}, rerun_once),
            ("ci: a lost job beside an unreadable one", ci_rerun,
             {**first_try, "runs/1/jobs": failed_jobs(11, 12), "jobs/12": evicted, "12/annotations": []}, {}, rerun_once),
            ("ci: a workspace fault beside an unreadable job", ci_rerun, {**first_try, "runs/1/jobs": failed_jobs(11)},
             {"log_result": done("EACCES: permission denied")}, rerun_once),
            ("deploy: unreadable jobs", deploy_rerun, {}, {}, deferred),
            ("deploy: an unreadable job", deploy_rerun, {"runs/1/jobs": failed_jobs(11)}, {}, deferred),
            ("deploy: unreadable annotations", deploy_rerun, {"runs/1/jobs": failed_jobs(11), "jobs/11": evicted}, {}, deferred),
            ("deploy: a real code failure beside an unreadable job", deploy_rerun,
             {"runs/1/jobs": failed_jobs(11, 12), "jobs/12": broke, "12/annotations": []}, {}, nothing),
            ("deploy: every job lost", deploy_rerun,
             {"runs/1/jobs": failed_jobs(11), "jobs/11": evicted, "11/annotations": []}, {}, rerun_once),
        ):
            cases[f"re-run, {name}"] = lambda fn=fn, a=answers, k=kwargs, w=want: rerun_case(fn, a, **k) == w

        # 6. core_upgrade.open_staleness_issue and its callers
        def staleness(code):
            with patch("consumer.extensions.biffo.core_upgrade.run_bounded", return_value=code), \
                 patch("consumer.extensions.biffo.core_upgrade.env_for", return_value={}):
                return core_upgrade.open_staleness_issue(REPO)

        cases["open_staleness_issue: a failed read is COULD_NOT_READ, not None"] = lambda: staleness(UNREAD) is COULD_NOT_READ
        cases["open_staleness_issue: bad output is COULD_NOT_READ"] = lambda: staleness(done("{")) is COULD_NOT_READ
        cases["open_staleness_issue: none open is None"] = lambda: staleness(done("[]")) is None

        def filed_nothing(fn):
            with patch("consumer.extensions.biffo.core_upgrade.open_staleness_issue", return_value=COULD_NOT_READ), \
                 patch("consumer.extensions.biffo.core_wait._file_staleness_issue") as file, \
                 patch("consumer.waiting.wait_on") as wait, \
                 patch("consumer.waiting.recheck") as recheck:
                out = fn()
            return out, file, wait, recheck

        def ensure():
            out, file, wait, recheck = filed_nothing(lambda: core_upgrade._ensure_staleness_issue(REPO))
            return out is None and not file.called and not wait.called and not recheck.called
        cases["_ensure_staleness_issue: files nothing"] = ensure

        def wait_on_fix():
            out, file, wait, _ = filed_nothing(lambda: core_upgrade.wait_staleness_on_template_fix(REPO, 3))
            return out is COULD_NOT_READ and not file.called and not wait.called
        cases["wait_staleness_on_template_fix: COULD_NOT_READ, files and waits on nothing"] = wait_on_fix

        def upgrade_target():
            out, file, _, _ = filed_nothing(lambda: core_wait._core_upgrade_target(REPO))
            return out is COULD_NOT_READ and not file.called
        cases["_core_upgrade_target: COULD_NOT_READ (no issue filed beside an upgrade)"] = upgrade_target

        def upgrade_target_after_supersede():
            with patch("consumer.extensions.biffo.core_upgrade.open_staleness_issue", side_effect=[None, COULD_NOT_READ]), \
                 patch("consumer.open_pr_dependency.list_open_prs",
                       return_value=[{"number": 4, "headRefName": "biffo/core-upgrade-1.0.0-to-1.1.0"}]), \
                 patch("consumer.extensions.biffo.core_upgrade.supersede_stuck_upgrade", return_value=4):
                return core_wait._core_upgrade_target(REPO) is COULD_NOT_READ
        cases["_core_upgrade_target: unreadable after a supersede is COULD_NOT_READ, not None"] = upgrade_target_after_supersede

        def upstream_met():
            rec = {"reason": core_wait.UPSTREAM_WAIT_REASON, "targets": [(f"o/{core_wait.TEMPLATE_REPO_NAME}", 3)]}
            with patch("consumer.extensions.biffo.core_upgrade.open_staleness_issue", return_value=COULD_NOT_READ), \
                 patch("consumer.retry.failed") as failed, \
                 patch("consumer.waiting.wait_on") as wait:
                out = core_wait.on_upstream_wait_met(deploy_gate.Item(REPO, 5), rec)
            return isinstance(out, str) and "could not be read" in out and failed.called and not wait.called
        cases["on_upstream_wait_met: unreadable is a wait retried by the check pass, not 'closer re-runs'"] = upstream_met

        # 7. template_routing
        def templates(fn, *args, code):
            with patch("consumer.extensions.biffo.template_routing._run", return_value=code), \
                 patch("consumer.extensions.biffo.template_routing.env_for", return_value={}):
                return fn(*args)

        cases["find_existing_issue: a failed read is COULD_NOT_READ, not None"] = lambda: (
            templates(template_routing.find_existing_issue, REPO, 5, code=UNREAD) is COULD_NOT_READ)
        cases["find_existing_issue: bad output is COULD_NOT_READ"] = lambda: (
            templates(template_routing.find_existing_issue, REPO, 5, code=done("{")) is COULD_NOT_READ)
        cases["find_existing_issue: none is None"] = lambda: (
            templates(template_routing.find_existing_issue, REPO, 5, code=done("[]")) is None)
        cases["find_issue_naming_paths: a failed read is COULD_NOT_READ, not None"] = lambda: (
            templates(template_routing.find_issue_naming_paths, ["a/b"], code=UNREAD) is COULD_NOT_READ)
        cases["find_issue_naming_paths: none is None"] = lambda: (
            templates(template_routing.find_issue_naming_paths, ["a/b"], code=done("[]")) is None)

        def owner_choice(found):
            with patch("consumer.waiting.find_record", return_value=found):
                return template_routing._owner_choice(("o/template", 3))

        cases["_owner_choice: an unreadable record is COULD_NOT_READ, not None"] = lambda: (
            owner_choice((COULD_NOT_READ, COULD_NOT_READ)) is COULD_NOT_READ)
        cases["_owner_choice: no record is None"] = lambda: owner_choice((None, None)) is None

        def link(choice, stale=None):
            with patch("consumer.waiting.is_met", return_value=True), \
                 patch("consumer.extensions.biffo.template_routing._owner_choice", return_value=choice), \
                 patch("consumer.extensions.biffo.core_upgrade.open_staleness_issue", return_value=stale), \
                 patch("consumer.waiting.clear_waits") as clear, \
                 patch("consumer.waiting.wait_on") as wait, \
                 patch("consumer.escalate.fail") as fail, \
                 patch("consumer.extensions.biffo.template_routing._run") as run, \
                 patch("consumer.extensions.biffo.template_routing.env_for", return_value={}):
                try:
                    template_routing.link_dependency(REPO, 5, 3)
                except pool.RecordUnread:
                    return "deferred", (clear, wait, fail, run)
                return "went on", (clear, wait, fail, run)

        cases["link_dependency: an unreadable owner choice defers and acts on nothing"] = lambda: (
            lambda r: r[0] == "deferred" and not any(m.called for m in r[1]))(link(COULD_NOT_READ))
        cases["link_dependency: unreadable staleness issues defer, no needs-human"] = lambda: (
            lambda r: r[0] == "deferred" and not any(m.called for m in r[1]))(link(None, COULD_NOT_READ))
        cases["link_dependency: a current instance with a readable none is still needs-human"] = lambda: (
            link(None, None)[1][2].called)

        def route_owned(found):
            with patch("consumer.extensions.biffo.template_routing.load_manifest", return_value={}), \
                 patch("consumer.extensions.biffo.template_routing.env_for", return_value={}), \
                 patch("consumer.extensions.biffo.template_routing._changed_paths", return_value=["t/x"]), \
                 patch("consumer.extensions.biffo.template_routing.split_paths", return_value=(["t/x"], [])), \
                 patch("consumer.extensions.biffo.template_routing.warn_only_prefixes", return_value=[]), \
                 patch("consumer.extensions.biffo.template_routing._template_problems", return_value=[]), \
                 patch("consumer.extensions.biffo.template_routing._run", return_value=done("diff")), \
                 patch("consumer.extensions.biffo.template_routing.find_existing_issue", return_value=found), \
                 patch("consumer.extensions.biffo.template_routing.file_cross_repo_issue", return_value=9) as file, \
                 patch("consumer.just_filed.record"), \
                 patch("consumer.extensions.biffo.template_routing.link_dependency") as linked, \
                 patch("consumer.extensions.biffo.template_routing._revert_paths") as revert:
                try:
                    template_routing.route_template_owned(Path("."), REPO, 5, "title")
                except pool.RecordUnread:
                    return "deferred", (file, linked, revert)
                return "went on", (file, linked, revert)

        cases["route_template_owned: an unreadable template lookup defers, files and reverts nothing"] = lambda: (
            lambda r: r[0] == "deferred" and not any(m.called for m in r[1]))(route_owned(COULD_NOT_READ))
        cases["route_template_owned: nothing found still files"] = lambda: route_owned(None)[1][0].called

        def route_pr(existing, naming, head_ref="feature"):
            tp = template_routing
            with patch.object(tp, "load_manifest", return_value={}), \
                 patch.object(tp, "env_for", return_value={}), \
                 patch.object(tp, "split_paths", return_value=(["t/x"], [])), \
                 patch.object(tp, "warn_only_prefixes", return_value=[]), \
                 patch.object(tp, "_run", return_value=done("t/x\0")), \
                 patch.object(tp, "find_existing_issue", return_value=existing), \
                 patch.object(tp, "find_issue_naming_paths", return_value=naming), \
                 patch.object(tp, "file_cross_repo_issue", return_value=9) as file, \
                 patch("consumer.just_filed.record"), \
                 patch.object(tp, "link_dependency", return_value=True) as linked:
                try:
                    out = tp.route_refused_pr(Path("."), REPO, 5, "t", "builder", "refused: template-owned t/x", head_ref)
                except pool.RecordUnread:
                    return "deferred", (file, linked)
                return out, (file, linked)

        cases["route_refused_pr: an unreadable existing-issue lookup defers (not None, which escalates)"] = lambda: (
            lambda r: r[0] == "deferred" and not any(m.called for m in r[1]))(route_pr(COULD_NOT_READ, None))
        cases["route_refused_pr: an unreadable naming-paths lookup defers, files nothing"] = lambda: (
            lambda r: r[0] == "deferred" and not any(m.called for m in r[1]))(route_pr(None, COULD_NOT_READ))
        cases["route_refused_pr: nothing found still files and links"] = lambda: (
            lambda r: isinstance(r[0], str) and r[1][0].called and r[1][1].called)(route_pr(None, None))

        def route_pr_upgrade():
            tp = template_routing
            with patch.object(core_upgrade, "wait_staleness_on_template_fix", return_value=COULD_NOT_READ), \
                 patch("consumer.escalate.fail") as fail:
                out = route_pr(7, None, head_ref="biffo/core-upgrade-1.0.0-to-1.1.0")
            return out[0] == "deferred" and not fail.called
        cases["route_refused_pr: an upgrade PR with unreadable staleness issues defers, no needs-human"] = route_pr_upgrade

        def bounce(view):
            with patch("consumer.issue_state.current_issue_view", return_value=view), \
                 patch("consumer.waiting._clear") as clear, \
                 patch("consumer.transition.transition", return_value=True) as transition, \
                 patch("consumer.extensions.biffo.template_routing._run") as run, \
                 patch("consumer.extensions.biffo.template_routing.env_for", return_value={}), \
                 patch("consumer.extensions.biffo.template_routing._close_template_issue", return_value="closed") as close:
                try:
                    template_routing.bounce(3, template_routing.marker(REPO, 5), "ask", "why")
                except pool.RecordUnread:
                    return "deferred", (clear, transition, run, close)
                return "went on", (clear, transition, run, close)

        cases["bounce: an unreadable source closes and releases nothing"] = lambda: (
            lambda r: r[0] == "deferred" and not any(m.called for m in r[1]))(bounce(None))
        cases["bounce: a closed source is not released but the template issue is closed"] = lambda: (
            lambda r: r[0] == "went on" and r[1][3].called and not r[1][1].called)(bounce((True, set())))

        # 8. dev_dispatch.check_target, dispatch, runnable and closure._route_dev_dispatch
        dispatch_d = dev_dispatch.Dispatch(REPO, "w.yml")
        workflow = "on:\n  workflow_dispatch: {}\njobs: {}\n"

        def dev_gh(*, branch="ok", content="ok", runs="ok"):
            def gh(args, repo, stdin=None):
                path = args[-1] if args[:2] == ["gh", "api"] and "POST" not in args else ""
                if "/branches/" in path:
                    answer = {"ok": done(json.dumps({"commit": {"sha": FULL}})), "502": UNREAD, "404": GONE}[branch]
                elif "/contents/" in path:
                    import base64
                    answer = {"ok": done(json.dumps({"content": base64.b64encode(workflow.encode()).decode()})),
                              "502": UNREAD, "404": GONE}[content]
                elif "/runs?" in path:
                    answer = done(json.dumps({"workflow_runs": []})) if runs == "ok" else UNREAD
                else:
                    answer = done("{}")  # the dispatch POST
                gh.calls.append(args)
                return answer
            gh.calls = []
            return gh

        def target(**kw):
            gh = dev_gh(**kw)
            with patch("consumer.dev_dispatch._run", side_effect=gh), \
                 patch("consumer.repos.load_enabled_repos", return_value={REPO}):
                return dev_dispatch.check_target(dispatch_d)

        cases["check_target: an unreadable branch is COULD_NOT_READ, not 'has no dev branch'"] = lambda: (
            target(branch="502") == (COULD_NOT_READ, ""))
        cases["check_target: a 404 branch is still 'has no dev branch'"] = lambda: (
            "has no `dev` branch" in (target(branch="404")[0] or ""))
        cases["check_target: an unreadable workflow file is COULD_NOT_READ, not 'cannot be read'"] = lambda: (
            target(content="502") == (COULD_NOT_READ, ""))
        cases["check_target: a 404 workflow file is still a refusal"] = lambda: (
            "cannot be read" in (target(content="404")[0] or ""))
        cases["check_target: a readable dev-only workflow is allowed"] = lambda: target() == (None, FULL)

        def dispatch_with(runs):
            gh = dev_gh(runs=runs)
            with patch("consumer.dev_dispatch._run", side_effect=gh), patch("consumer.dev_dispatch._sleep"):
                out = dev_dispatch.dispatch(dispatch_d, FULL)
            return out, any("POST" in c for c in gh.calls)

        cases["dispatch: unreadable runs is COULD_NOT_READ and nothing is dispatched"] = lambda: (
            dispatch_with("502") == ((COULD_NOT_READ, ""), False))
        cases["dispatch: a readable empty runs list dispatches"] = lambda: dispatch_with("ok")[1] is True

        def runnable(**kw):
            dev_dispatch._decided.clear()
            gh = dev_gh(**kw)
            with patch("consumer.dev_dispatch.will_run", return_value=False), \
                 patch("consumer.dev_dispatch._trigger_events", return_value={"workflow_dispatch": {}}), \
                 patch("consumer.dev_dispatch._disabled", return_value=False), \
                 patch("consumer.dev_dispatch._run", side_effect=gh), patch("consumer.dev_dispatch._sleep"), \
                 patch("consumer.repos.load_enabled_repos", return_value={REPO}):
                out = dev_dispatch.runnable(("workflow_succeeded", (REPO, "w.yml", FULL)))
            return out[0], any("POST" in c for c in gh.calls), bool(dev_dispatch._decided)

        cases["runnable: an unreadable branch is KEEP (not REFUSED), nothing dispatched, not remembered"] = lambda: (
            runnable(branch="502") == (dev_dispatch.KEEP, False, False))
        cases["runnable: unreadable runs is KEEP, nothing dispatched"] = lambda: (
            runnable(runs="502")[:2] == (dev_dispatch.KEEP, False))

        def route_dev(**kw):
            gh = dev_gh(**kw)
            with patch("consumer.dev_dispatch._run", side_effect=gh), \
                 patch("consumer.repos.load_enabled_repos", return_value={REPO}), \
                 patch("consumer.paid_gate.gate_dispatch", return_value=None), \
                 patch("consumer.dev_dispatch.is_paid", return_value=False), \
                 patch("consumer.closure._not_close") as not_close, \
                 patch("consumer.closure._cannot_verify") as cannot, \
                 patch("consumer.waiting.wait_on", return_value=True) as wait:
                try:
                    out = closure._route_dev_dispatch(REPO, 5, "t", "b", "dev", "text", "", [dispatch_d])
                except pool.RecordUnread:
                    out = "deferred"
            return out, not_close.called, cannot.called, wait.called, any("POST" in c for c in gh.calls)

        cases["_route_dev_dispatch: an unreadable dev branch defers, not needs-human"] = lambda: (
            route_dev(branch="502") == ("deferred", False, False, False, False))
        cases["_route_dev_dispatch: an unreadable workflow file defers, not needs-human"] = lambda: (
            route_dev(content="502") == ("deferred", False, False, False, False))
        cases["_route_dev_dispatch: unreadable runs defer, nothing dispatched"] = lambda: (
            route_dev(runs="502") == ("deferred", False, False, False, False))
        cases["_route_dev_dispatch: a 404 branch is still a refusal to needs-human"] = lambda: (
            route_dev(branch="404")[1] is True)

        failed = []
        for name, case in cases.items():
            try:
                if case() is not True:
                    failed.append(name)
            except Exception as e:  # noqa: BLE001
                failed.append(f"{name}: {e!r}")
        self.assertEqual(failed, [])


def _with_pr(pr, fn):
    with patch("consumer.waiting._gh_json", return_value=pr):
        return fn()


def _fetch_two_repos():
    def gh_json(args, env):
        return None if "o/bad" in args[-1] else [[{"created_at": "2027-01-01T00:00:00Z"}]]

    with patch("consumer.self_verify._gh_json", side_effect=gh_json), \
         patch("consumer.self_verify.env_for", return_value={}):
        return self_verify.fetch_comments_since({REPO, "o/bad"}, "2026-01-01T00:00:00Z")


class LaterRunWhoseContainmentCannotBeReadIsNotFailed(unittest.TestCase):
    def test_the_wait_is_unknown_and_never_met_or_failed(self):
        from consumer import waiting

        with patch("consumer.checks._gh", side_effect=runs_gh(contained=None)):
            res = checks.workflow_succeeded(REPO, "ci.yml", FULL)
        self.assertFalse(res["ok"])
        self.assertNotIn("failed", res)
        self.assertTrue(res["evidence"].startswith("error:"), res)
        with patch("consumer.checks.workflow_succeeded", return_value=res):
            self.assertEqual(waiting.check_met(("workflow_succeeded", (REPO, "ci.yml", FULL))), waiting.UNKNOWN)

    def test_a_readable_later_run_that_does_not_contain_it_still_fails_the_wait(self):
        with patch("consumer.checks._gh", side_effect=runs_gh(contained=False)):
            self.assertTrue(checks.workflow_succeeded(REPO, "ci.yml", FULL).get("failed"))


class DeployFailureWithUnreadableDedupIsRedelivered(unittest.TestCase):
    def test_the_event_is_left_for_redelivery_and_nothing_is_filed_or_checked_out(self):
        with patch("consumer.deploy_watch._run", return_value=UNREAD), \
             patch("consumer.deploy_watch.env_for", return_value={}), \
             patch("consumer.deploy_watch.rerun_lost_deploy_jobs", return_value=False), \
             patch("consumer.deploy_watch.checkout_pr") as checkout, \
             patch("consumer.deploy_watch.file_deploy_failure_issue") as file:
            with self.assertRaises(pool.RecordUnread):
                deploy_watch.watch_deploy_failure(REPO, "Deploy", 1, "https://x/1", "dev", "dev")
        checkout.assert_not_called()
        file.assert_not_called()

    def test_a_successful_lookup_with_one_open_still_skips(self):
        with patch("consumer.deploy_watch._run", return_value=done("7\n")), \
             patch("consumer.deploy_watch.env_for", return_value={}), \
             patch("consumer.deploy_watch.rerun_lost_deploy_jobs", return_value=False):
            self.assertIn("already exists",
                          deploy_watch.watch_deploy_failure(REPO, "Deploy", 1, "https://x/1", "dev", "dev"))


class TemplateBounceWithUnreadableSourceClosesNothing(unittest.TestCase):
    def test_nothing_is_cleared_released_commented_or_closed(self):
        with patch("consumer.issue_state.current_issue_view", return_value=None), \
             patch("consumer.waiting._clear") as clear, \
             patch("consumer.transition.transition") as transition, \
             patch("consumer.extensions.biffo.template_routing._run") as run, \
             patch("consumer.extensions.biffo.template_routing.env_for", return_value={}):
            with self.assertRaises(pool.RecordUnread):
                template_routing.bounce(3, template_routing.marker(REPO, 5), "ask", "why")
        clear.assert_not_called()
        transition.assert_not_called()
        run.assert_not_called()


class CheckTargetWithUnreadableBranchDoesNotGoToNeedsHuman(unittest.TestCase):
    def test_the_closer_step_is_deferred(self):
        d = dev_dispatch.Dispatch(REPO, "w.yml")
        with patch("consumer.dev_dispatch._run", return_value=UNREAD), \
             patch("consumer.repos.load_enabled_repos", return_value={REPO}), \
             patch("consumer.closure._not_close") as not_close, \
             patch("consumer.closure._cannot_verify") as cannot_verify:
            with self.assertRaises(pool.RecordUnread):
                closure._route_dev_dispatch(REPO, 5, "t", "b", "dev", "text", "", [d])
        not_close.assert_not_called()
        cannot_verify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
