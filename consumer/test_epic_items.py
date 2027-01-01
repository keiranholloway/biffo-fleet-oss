"""ADR-0020 path 7: an epic is an item. One in-memory GitHub, and an epic followed through every row
of the issue's table with real comment and closed-milestone webhook payloads."""
import json
import subprocess
import unittest
from unittest.mock import patch

from consumer import run_item
from consumer import epic, poll
from consumer.test_poll import SECRET, attrs, sign

REPO = "owner/repo"
PLAN = (
    f"{epic.PLAN_COMMENT_MARKER} -- reply **Approved** to create these milestones\n\n"
    "reasoning\n\n### Milestone: First piece\nDo the first thing.\n\n### Milestone: Second piece\nDo the second.\n\n"
    "VERDICT: PLAN"
)


class FakeGitHub:
    """The `gh` calls the epic path makes, against {(repo, n): issue}."""

    def __init__(self, issues=None):
        self.issues = {}
        self.next = 100
        for key, v in (issues or {}).items():
            self.issues[key] = {"state": "open", "labels": set(), "title": "an epic", "body": "the goal",
                                "comments": [], **v}
            self.issues[key]["labels"] = set(self.issues[key]["labels"])

    def add_comment(self, key, body):
        comments = self.issues[key]["comments"]
        comments.append({"id": len(comments) + 1 + key[1] * 1000, "body": body,
                         "author": {"login": "biffo-fleet[bot]", "type": "Bot"}, "user": {"login": "biffo-fleet[bot]"}})

    def labels(self, repo, n):
        return self.issues[(repo, n)]["labels"]

    def comments_with(self, repo, n, text):
        return [c["body"] for c in self.issues[(repo, n)]["comments"] if text in c["body"]]

    def run(self, args, *_a, **_k):
        args = list(args)
        ok = lambda out="": subprocess.CompletedProcess(args, 0, out, "")  # noqa: E731
        if args[:1] != ["gh"]:
            return ok()
        opt = lambda flag: [args[i + 1] for i, a in enumerate(args[:-1]) if a == flag]  # noqa: E731
        repo = (opt("--repo") or [""])[0]
        if args[1] == "api":
            path = next((a for a in args[2:] if a.startswith("repos/")), "")
            parts = path.split("/")
            if "PATCH" in args:
                cid = int(parts[-1])
                body = next(a[5:] for a in args if a.startswith("body="))
                for issue in self.issues.values():
                    for c in issue["comments"]:
                        if c["id"] == cid:
                            c["body"] = body
                return ok()
            if parts[3] == "commits":
                return ok(json.dumps({"sha": "a" * 40}))
            key = ("/".join(parts[1:3]), int(parts[4]))
            parts[-1] = parts[-1].split("?")[0]
            if parts[-1] == "comments" and "-f" in args:
                self.add_comment(key, next(a[5:] for a in args if a.startswith("body=")))
                return ok()
            if parts[-1] == "comments":
                return ok("\n".join(json.dumps(c) for c in self.issues[key]["comments"]))
            issue = self.issues.get(key)
            if issue is None:
                return subprocess.CompletedProcess(args, 1, "", "Not Found (HTTP 404)")
            return ok(json.dumps({"state": issue["state"], "labels": [{"name": n} for n in sorted(issue["labels"])]}))
        verb, number = args[2], args[3] if len(args) > 3 else ""
        if args[1] == "label":
            return ok()
        if args[1] == "pr":
            return ok("[]")
        if args[1] == "issue" and verb == "list" and opt("--search"):  # the one-shot migration's milestone search
            marker = opt("--search")[0].split('"')[1]
            rows = [{"number": n, "state": i["state"].upper()} for (r, n), i in self.issues.items()
                    if r == repo and i["body"].startswith(marker)]
            return ok(json.dumps(rows))
        if args[1] == "issue" and verb == "list" and "title" in ",".join(opt("--json")):
            label = (opt("--label") or [""])[0]
            rows = [{"number": n, "title": i["title"], "body": i["body"], "labels": [{"name": x} for x in sorted(i["labels"])]}
                    for (r, n), i in self.issues.items() if r == repo and i["state"] == "open" and label in i["labels"]]
            return ok(json.dumps(rows))
        if args[1] == "issue" and verb == "list":
            label = (opt("--label") or [""])[0]
            rows = [{"number": n, "comments": i["comments"]} for (r, n), i in self.issues.items()
                    if r == repo and i["state"] == "open" and label in i["labels"]]
            return ok(json.dumps(rows))
        if args[1] == "issue" and verb == "create":
            self.next += 1
            self.issues[(repo, self.next)] = {"state": "open", "labels": set(), "title": opt("--title")[0],
                                              "body": opt("--body")[0], "comments": []}
            return ok(f"https://github.com/{repo}/issues/{self.next}\n")
        key = (repo, int(number)) if number.isdigit() else None
        issue = self.issues[key]
        if verb == "view":
            what = ",".join(opt("--json"))
            jq = (opt("--jq") or [""])[0]
            if what == "labels":
                return ok(json.dumps(sorted(issue["labels"])))
            if what == "state,labels":
                return ok(json.dumps({"state": issue["state"].upper(), "labels": [{"name": n} for n in sorted(issue["labels"])]}))
            if what == "comments":
                return ok(json.dumps(issue["comments"]))
            return ok(json.dumps({"title": issue["title"], "body": issue["body"], "state": issue["state"].upper(),
                                  "url": f"https://github.com/{repo}/issues/{number}"}))
        if verb == "edit":
            issue["labels"] |= set(opt("--add-label"))
            issue["labels"] -= set(opt("--remove-label"))
        elif verb == "comment":
            self.add_comment(key, opt("--body")[0])
        elif verb == "close":
            issue["state"] = "closed"
        return ok()

    def __enter__(self):
        self._patches = [
            patch("subprocess.run", side_effect=self.run),
            patch("consumer.epic.run_bounded", side_effect=self.run),
            patch("consumer.credentials.gh_token_for", return_value="test-token"),
            patch("consumer.waiting.load_enabled_repos", return_value={REPO}),
            patch("consumer.epic.load_enabled_repos", return_value={REPO}),
            patch("consumer.poll.load_enabled_repos", return_value=[REPO]),
            patch("consumer.poll.fleet_bot_login", return_value="fleet-bot"),
            patch("consumer.waiting._ensure_waiting_label"),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


def webhook(event, payload):
    body = json.dumps(payload)
    return poll.route_message(SECRET, body, attrs(event, sign(body)))


def owner_comment(gh, number, text):
    labels = sorted(gh.labels(REPO, number))
    return webhook("issue_comment", {
        "action": "created", "repository": {"full_name": REPO, "default_branch": "main"},
        "issue": {"number": number, "title": "an epic", "body": "the goal", "labels": [{"name": n} for n in labels]},
        "comment": {"body": text, "author_association": "OWNER", "user": {"login": "example-owner", "type": "User"}},
    })


def human_closes(gh, number):
    gh.issues[(REPO, number)]["state"] = "closed"
    return webhook("issues", {
        "action": "closed", "sender": {"login": "example-owner", "type": "User"},
        "repository": {"full_name": REPO, "default_branch": "main"},
        "issue": {"number": number, "title": "m", "body": "Part of #1\n\nx", "labels": []},
    })


class EpicLifecycleTest(unittest.TestCase):
    def _plan(self, gh, text=PLAN):
        with patch("consumer.epic.checkout_pr", return_value="/tmp/wd"), patch("consumer.epic.cleanup"), \
                patch("consumer.epic.write_dispatch_status"), patch("consumer.epic.install_dependencies", return_value=""), \
                patch("consumer.epic.owner_input") as owner, \
                patch("consumer.epic.open_referenced_issues", return_value={}), \
                patch("consumer.epic.run_planner_check", return_value=("PLAN", text)) as planner:
            owner.return_value.section.return_value = ""
            return epic.dispatch_planner(REPO, 1, "an epic", "the goal", "main"), planner

    def test_an_epic_follows_every_row_of_the_table(self):
        with FakeGitHub({(REPO, 1): {"labels": {"epic"}}}) as gh:
            # epic-plan-proposed -> needs-human: the planner's breakdown is the proposal.
            outcome, _ = self._plan(gh)
            self.assertIn("PLAN", outcome)
            self.assertEqual(gh.labels(REPO, 1), {"epic", "needs-human"})
            self.assertEqual(len(gh.comments_with(REPO, 1, epic.PLAN_COMMENT_MARKER)), 1)

            # owner adds `epic-approved` -> a bare "Approved" creates the milestones; the epic waits on them.
            owner_comment(gh, 1, "Approved")
            self.assertEqual(gh.labels(REPO, 1), {"epic", "waiting"})
            milestones = [n for (r, n), i in gh.issues.items() if i["body"].startswith("Part of #1")]
            self.assertEqual(len(milestones), 2)
            record = gh.comments_with(REPO, 1, "fleet-record")[0]
            for n in milestones:
                self.assertIn(f"item({REPO}#{n})", record)

            # all milestones closed, by any path -> the closer checks the epic's own criteria; nobody is asked to
            # validate. Here it finds a gap: a new milestone, its condition recorded, back to waiting.
            checked = []

            def closer_finds_a_gap(repo, n, **_):
                checked.append(n)
                return epic.file_gap_milestone(repo, n, "Epic #1 gap: pagination",
                                               "the export endpoint still lacks pagination", "The closer")

            with patch("consumer.closure.recheck_closure", side_effect=closer_finds_a_gap):
                human_closes(gh, milestones[0])
                self.assertEqual(gh.labels(REPO, 1), {"epic", "waiting"})
                self.assertEqual(checked, [])  # one milestone still open: no closure check yet
                human_closes(gh, milestones[1])
            self.assertEqual(checked, [1])
            self.assertFalse(gh.comments_with(REPO, 1, "Epic validation requested"))
            self.assertEqual(gh.labels(REPO, 1), {"epic", "waiting"})
            gap = max(n for (r, n) in gh.issues)
            self.assertTrue(gh.issues[(REPO, gap)]["body"].startswith("Part of #1"))
            self.assertIn(f"item({REPO}#{gap})", gh.comments_with(REPO, 1, "fleet-record")[0])
            self.assertEqual(len(gh.comments_with(REPO, 1, "fleet-record")), 1)  # edited in place

            # the gap milestone closes -> the closer checks again; this time the epic's criteria are met.
            def closer_closes(repo, n, **_):
                from consumer.routes import CLOSED
                from consumer.transition import Item, transition

                checked.append(n)
                return "CLOSE: closed" if transition(Item(repo, n), CLOSED) else "close FAILED"

            with patch("consumer.closure.recheck_closure", side_effect=closer_closes):
                human_closes(gh, gap)
            self.assertEqual(checked, [1, 1])
            self.assertEqual(gh.issues[(REPO, 1)]["state"], "closed")

    def test_an_owner_comment_on_a_parked_epic_reruns_its_closure_check_never_the_plan(self):
        with FakeGitHub({(REPO, 1): {"labels": {"epic"}}}) as gh:
            self._plan(gh)
            owner_comment(gh, 1, "approved")
            milestones = sorted(n for (r, n), i in gh.issues.items() if i["body"].startswith("Part of #1"))
            gh.issues[(REPO, 1)]["labels"] = {"epic", "needs-human"}  # e.g. the closer could not verify it
            before = len(gh.issues)
            with patch("consumer.closure.recheck_closure", return_value="UNVERIFIED: needs-human") as closure:
                owner_comment(gh, 1, "Approved")
                closure.assert_not_called()  # milestones are still open: only the waits are re-checked
                for n in milestones:
                    human_closes(gh, n)
                closure.reset_mock()
                gh.issues[(REPO, 1)]["labels"] = {"epic", "needs-human"}
                owner_comment(gh, 1, "Approved")
            closure.assert_called_once_with(REPO, 1, trigger=run_item.OWNER_COMMENT)
            self.assertEqual(len(gh.issues), before)  # no milestone filed twice
            self.assertEqual(len(milestones), 2)

    def test_the_last_open_condition_closed_by_a_human_runs_the_closer_on_the_epic(self):
        with FakeGitHub({(REPO, 1): {"labels": {"epic"}}}) as gh:
            self._plan(gh)
            owner_comment(gh, 1, "approved")
            first, second = sorted(n for (r, n), i in gh.issues.items() if i["body"].startswith("Part of #1"))
            with patch("consumer.closure.recheck_closure", return_value="UNVERIFIED: needs-human") as closure:
                human_closes(gh, first)
                self.assertIn("waiting", gh.labels(REPO, 1))
                closure.assert_not_called()
                human_closes(gh, second)  # the epic's last open condition
            closure.assert_called_once_with(REPO, 1, trigger=run_item.EPIC_COMPLETION)

    def test_a_bare_approved_creates_the_milestones_and_any_other_comment_replans(self):
        with FakeGitHub({(REPO, 1): {"labels": {"epic"}}}) as gh:
            self._plan(gh)
            revised = PLAN.replace("Second piece", "Second piece, split").replace("Do the second.", "Do the second part.")
            with patch("consumer.epic.checkout_pr", return_value="/tmp/wd"), patch("consumer.epic.cleanup"), \
                    patch("consumer.epic.write_dispatch_status"), patch("consumer.epic.install_dependencies", return_value=""), \
                    patch("consumer.epic.owner_input") as owner, \
                    patch("consumer.epic.open_referenced_issues", return_value={}), \
                    patch("consumer.epic.run_planner_check", return_value=("PLAN", revised)) as planner:
                owner.return_value.section.return_value = ""
                owner_comment(gh, 1, "Please split the second milestone")
            planner.assert_called_once()
            self.assertEqual(len(gh.comments_with(REPO, 1, epic.PLAN_COMMENT_MARKER)), 2)
            self.assertEqual(gh.labels(REPO, 1), {"epic", "needs-human"})
            self.assertFalse([1 for (r, n), i in gh.issues.items() if i["body"].startswith("Part of #1")])
            owner_comment(gh, 1, "Approved")
            made = [i["title"] for (r, n), i in gh.issues.items() if i["body"].startswith("Part of #1")]
            self.assertEqual(sorted(made), ["First piece", "Second piece, split"])  # from the revised plan
            self.assertEqual(gh.labels(REPO, 1), {"epic", "waiting"})

    def test_a_second_approval_never_creates_the_milestones_twice(self):
        with FakeGitHub({(REPO, 1): {"labels": {"epic"}}}) as gh:
            self._plan(gh)
            owner_comment(gh, 1, "Approved")
            count = len(gh.issues)
            owner_comment(gh, 1, "Approved")  # the epic is `waiting` now: not a DECISION
            self.assertEqual(len(gh.issues), count)

    def test_the_epic_approved_label_no_longer_does_anything(self):
        with FakeGitHub({(REPO, 1): {"labels": {"epic", "needs-human"}}}) as gh:
            self.assertIsNone(webhook("issues", {
                "action": "labeled", "label": {"name": "epic-approved"}, "sender": {"login": "example-owner", "type": "User"},
                "repository": {"full_name": REPO, "default_branch": "main"},
                "issue": {"number": 1, "title": "t", "body": "b", "labels": []}}))
            self.assertFalse([1 for (r, n) in gh.issues if n > 1])


if __name__ == "__main__":
    unittest.main()
