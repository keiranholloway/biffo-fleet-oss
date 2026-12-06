"""The fleet cuts a release nothing else will publish, and `release_published` recognises a tag-only release.
Items waited on `release_published(example-org/example-ui,
v1.2.0)`: that repo publishes on a tag push and makes no GitHub Release, and no fleet step pushed tags."""
from __future__ import annotations

import base64
import json
import subprocess
import unittest
from unittest.mock import patch

from consumer import checks, release_cut, waiting

REPO = "o/ui"
HEAD = "a" * 40
MOVED = "b" * 40
TAG_OBJ = "t" * 40
PUBLISH = "on:\n  push:\n    tags:\n      - 'v*'\n  workflow_dispatch:\n"
CI = "on:\n  push:\n    branches: [dev]\n  pull_request:\n"
CORE_TAG = "on:\n  push:\n    branches: [dev]\n"


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


class Gh:
    """The GitHub API release_cut and checks.release_published read, plus the writes they make."""

    def __init__(self, *, tags=("v1.1.1", "v1.0.0"), existing=(), releases=(), branches=("dev",), default="dev",
                 runs=(("TypeScript", "completed", "success"),), statuses=None, files=None, workflows=None,
                 tag_runs=(), post_error=""):
        self.tags, self.existing, self.releases = list(tags), set(existing), list(releases)
        self.branches, self.default, self.runs, self.statuses = list(branches), default, list(runs), statuses
        self.files = {"package.json": json.dumps({"name": "@o/ui", "version": "1.2.0"})} if files is None else files
        self.workflows = {"ci.yml": CI, "publish.yml": PUBLISH} if workflows is None else workflows
        self.tag_runs, self.post_error = list(tag_runs), post_error
        self.posted: list[tuple[str, dict]] = []

    def respond(self, path: str):
        """(found, payload) for a GET of `path`."""
        if path == f"repos/{REPO}":
            return True, {"default_branch": self.default}
        for b in self.branches:
            if path == f"repos/{REPO}/branches/{b}":
                return True, {"commit": {"sha": HEAD}}
        if path.startswith(f"repos/{REPO}/git/ref/tags/"):
            return path.rsplit("/", 1)[1] in self.existing, {"ref": "x"}
        if path.startswith(f"repos/{REPO}/releases/tags/"):
            tag = path.rsplit("/", 1)[1]
            return tag in self.releases, {"draft": False, "published_at": "2031-10-10T00:00:00Z"}
        if path.startswith(f"repos/{REPO}/releases?"):
            return True, [{"tag_name": t} for t in self.releases][:1]
        if path.startswith(f"repos/{REPO}/tags?"):
            return True, [{"name": t} for t in self.tags]
        if path == f"repos/{REPO}/commits/{HEAD}/check-runs?per_page=100":
            return True, {"check_runs": [{"name": n, "status": s, "conclusion": c} for n, s, c in self.runs]}
        if path == f"repos/{REPO}/commits/{HEAD}/status":
            return True, self.statuses or {"total_count": 0, "state": "pending"}
        if path.startswith(f"repos/{REPO}/contents/.github/workflows?") or path == f"repos/{REPO}/contents/.github/workflows":
            return True, [{"name": n} for n in self.workflows]
        if path.startswith(f"repos/{REPO}/contents/.github/workflows/"):
            name = path.split("/contents/.github/workflows/", 1)[1].split("?", 1)[0]
            return name in self.workflows, {"content": b64(self.workflows.get(name, ""))}
        if path.startswith(f"repos/{REPO}/contents/"):
            name = path.split("/contents/", 1)[1].split("?", 1)[0]
            return name in self.files, {"content": b64(self.files.get(name, ""))}
        if path.startswith(f"repos/{REPO}/actions/runs?branch="):
            return True, {"workflow_runs": [{"path": f".github/workflows/{w}", "status": s, "conclusion": c}
                                            for w, s, c in self.tag_runs]}
        return False, None

    def run(self, args, repo, stdin=None):
        if "-X" in args and "POST" in args:
            path = args[args.index("POST") + 1]
            if self.post_error:
                return subprocess.CompletedProcess(args, 1, "", self.post_error)
            self.posted.append((path, json.loads(stdin or "{}")))
            return subprocess.CompletedProcess(args, 0, json.dumps({"sha": TAG_OBJ}), "")
        found, payload = self.respond(args[-1])
        return subprocess.CompletedProcess(args, 0 if found else 1, json.dumps(payload) if found else "", "" if found else "gh: Not Found (HTTP 404)")

    def gh(self, args, repo, env=None):  # checks._gh
        return self.run(["gh", *args], repo)


def ensure(gh: Gh, tag="v1.2.0", enabled=(REPO,)):
    with patch("consumer.dev_dispatch._run", side_effect=gh.run), \
         patch("consumer.repos.load_enabled_repos", return_value=set(enabled)):
        return release_cut.ensure(("release_published", (REPO, tag)))


def published(gh: Gh, tag="v1.2.0"):
    with patch("consumer.checks._gh", side_effect=gh.gh), patch("consumer.dev_dispatch._run", side_effect=gh.run):
        return checks.release_published.__wrapped__(REPO, tag)


class CutTest(unittest.TestCase):
    def setUp(self):
        release_cut._cut.clear()

    def test_a_tag_only_repo_gets_an_annotated_tag_at_the_dev_head(self):  # example-ui v1.2.0
        gh = Gh()
        self.assertEqual(ensure(gh)[0], release_cut.CUT)
        self.assertEqual([p for p, _ in gh.posted], [f"repos/{REPO}/git/tags", f"repos/{REPO}/git/refs"])
        self.assertEqual(gh.posted[0][1]["object"], HEAD)
        self.assertEqual(gh.posted[1][1], {"ref": "refs/tags/v1.2.0", "sha": TAG_OBJ})

    def test_a_repo_that_publishes_releases_gets_a_github_release(self):
        gh = Gh(releases=["v1.1.1"])
        self.assertEqual(ensure(gh)[0], release_cut.CUT)
        self.assertEqual(gh.posted[0][0], f"repos/{REPO}/releases")
        self.assertEqual(gh.posted[0][1]["target_commitish"], HEAD)

    def test_never_a_second_cut_and_never_a_moved_tag(self):
        gh = Gh()
        ensure(gh)
        self.assertEqual(ensure(gh), (release_cut.KEEP, ""))  # cut by this process
        gh2 = Gh(existing={"v1.2.0"})
        release_cut._cut.clear()
        self.assertEqual(ensure(gh2), (release_cut.KEEP, ""))  # the tag exists: never moved
        self.assertEqual(gh2.posted, [])

    def test_a_tag_someone_else_made_first_is_not_a_failure(self):
        self.assertEqual(ensure(Gh(post_error="Reference already exists"))[0], release_cut.CUT)

    def refused(self, gh, tag="v1.2.0"):
        outcome, why = ensure(gh, tag)
        self.assertEqual(outcome, release_cut.REFUSED, why)
        self.assertEqual(gh.posted, [])
        return why

    def test_refuses_a_tag_that_is_not_vxyz(self):
        self.assertIn("not a vX.Y.Z", self.refused(Gh(), "1.2.0"))
        self.assertIn("not a vX.Y.Z", self.refused(Gh(), "v1.2"))

    def test_refuses_a_tag_not_newer_than_the_latest(self):
        self.assertIn("not newer", self.refused(Gh(files={}), "v1.1.1"))
        self.assertIn("not newer", self.refused(Gh(files={}), "v1.0.5"))

    def test_refuses_a_production_branch(self):
        self.assertIn("staging or production", self.refused(Gh(branches=("production",), default="production")))

    def test_refuses_red_or_absent_ci(self):
        self.assertIn("not green", self.refused(Gh(runs=(("TypeScript", "completed", "failure"),))))
        self.assertIn("no CI ran", self.refused(Gh(runs=())))
        self.assertIn("statuses", self.refused(Gh(statuses={"total_count": 1, "state": "failure"})))

    def test_running_ci_waits_without_cutting(self):
        gh = Gh(runs=(("TypeScript", "in_progress", None),))
        self.assertEqual(ensure(gh), (release_cut.KEEP, ""))
        self.assertEqual(gh.posted, [])

    def test_refuses_a_version_file_that_disagrees(self):
        why = self.refused(Gh(files={"package.json": json.dumps({"version": "1.1.1"})}))
        self.assertIn("package.json is at 1.1.1, not 1.2.0", why)
        why = self.refused(Gh(files={"pyproject.toml": '[project]\nname = "x"\nversion = "1.1.0"\n'}))
        self.assertIn("pyproject.toml is at 1.1.0", why)

    def test_leaves_a_repo_that_tags_itself(self):  # a core-tag.yml workflow on push to dev
        gh = Gh(workflows={"core-tag.yml": CORE_TAG})
        self.assertEqual(ensure(gh, "core-v0.401.0"), (release_cut.KEEP, ""))
        self.assertEqual(gh.posted, [])

    def test_leaves_a_repo_the_fleet_does_not_run(self):
        gh = Gh()
        self.assertEqual(ensure(gh, enabled=()), (release_cut.KEEP, ""))
        self.assertEqual(gh.posted, [])

    def test_other_checks_are_untouched(self):
        self.assertEqual(release_cut.ensure(("workflow_succeeded", ("o/r", "x.yml", HEAD))), (release_cut.KEEP, ""))


class MovingHead(Gh):
    """A push lands on dev right after the guards read its head: later reads of the branch give MOVED."""

    head_reads = 0

    def respond(self, path: str):
        if path == f"repos/{REPO}/branches/dev":
            self.head_reads += 1
            # the first read of dev is integration_branch()'s existence check, the second the guards' head read
            return True, {"commit": {"sha": HEAD if self.head_reads <= 2 else MOVED}}
        return super().respond(path)


class GainsSelfTagging(Gh):
    """The checked head carries a core-tag.yml that dev did not have when its workflows were first read."""

    def respond(self, path: str):
        if path == f"repos/{REPO}/contents/.github/workflows?ref={HEAD}":
            return True, [{"name": "core-tag.yml"}]
        if path == f"repos/{REPO}/contents/.github/workflows/core-tag.yml?ref={HEAD}":
            return True, {"content": b64(CORE_TAG)}
        return super().respond(path)


class MovedHeadTest(unittest.TestCase):
    def setUp(self):
        release_cut._cut.clear()

    def test_a_head_that_moves_after_the_guards_read_it_is_never_tagged(self):
        for releases, field in (((), "object"), (("v1.1.1",), "target_commitish")):
            with self.subTest(field=field):
                release_cut._cut.clear()
                gh = MovingHead(releases=releases)
                self.assertEqual(ensure(gh)[0], release_cut.CUT)
                self.assertEqual(gh.posted[0][1][field], HEAD)
                self.assertEqual(gh.head_reads, 2)  # no read of the head after the guards'

    def test_the_self_tag_check_is_made_at_the_commit_to_be_tagged(self):
        gh = GainsSelfTagging()
        self.assertEqual(ensure(gh), (release_cut.KEEP, ""))
        self.assertEqual(gh.posted, [])


class TagOnlyReleaseTest(unittest.TestCase):
    def test_a_pushed_tag_whose_publish_run_succeeded_is_published(self):
        got = published(Gh(existing={"v1.2.0"}, tag_runs=[("publish.yml", "completed", "success")]))
        self.assertTrue(got["ok"], got)

    def test_a_pushed_tag_whose_publish_run_is_still_going_is_pending(self):
        got = published(Gh(existing={"v1.2.0"}, tag_runs=[("publish.yml", "in_progress", None)]))
        self.assertFalse(got["ok"])
        self.assertNotIn("failed", got)

    def test_a_failed_publish_run_is_failed(self):
        got = published(Gh(existing={"v1.2.0"}, tag_runs=[("publish.yml", "completed", "failure")]))
        self.assertTrue(got.get("failed"), got)

    def test_a_pushed_tag_with_no_publishing_workflow_is_the_release(self):
        got = published(Gh(existing={"v1.2.0"}, workflows={"ci.yml": CI}))
        self.assertTrue(got["ok"], got)

    def test_workflow_dispatch_runs_on_the_tag_ref_count(self):  # biffo-template core-v0.429.0
        wfs = {"publish-cli.yml": PUBLISH, "publish-design-tokens.yml": PUBLISH}
        gh = Gh(existing={"v1.2.0"}, workflows=wfs, tag_runs=[
            ("publish-cli.yml", "completed", "success"), ("publish-design-tokens.yml", "completed", "success")])
        self.assertTrue(published(gh)["ok"])

    def test_a_failed_workflow_dispatch_run_fails_the_check(self):
        wfs = {"publish-cli.yml": PUBLISH, "publish-design-tokens.yml": PUBLISH}
        gh = Gh(existing={"v1.2.0"}, workflows=wfs, tag_runs=[
            ("publish-cli.yml", "completed", "success"), ("publish-design-tokens.yml", "completed", "failure")])
        got = published(gh)
        self.assertFalse(got["ok"])
        self.assertTrue(got.get("failed"))

    def test_an_unpushed_tag_is_not_published(self):
        self.assertFalse(published(Gh())["ok"])

    def test_a_repo_that_makes_releases_still_needs_the_release(self):
        got = published(Gh(existing={"v1.2.0"}, releases=["v1.1.1"]))
        self.assertFalse(got["ok"])
        self.assertTrue(published(Gh(releases=["v1.2.0"]))["ok"])


class WaitTest(unittest.TestCase):
    def setUp(self):
        release_cut._cut.clear()

    def runnable(self, gh, tag="v1.2.0"):
        with patch("consumer.dev_dispatch._run", side_effect=gh.run), \
             patch("consumer.repos.load_enabled_repos", return_value={REPO}):
            return waiting._runnable_checks([("release_published", (REPO, tag))])

    def test_recording_the_wait_cuts_the_release_and_keeps_the_check(self):
        gh = Gh()
        checks_out, moved, refused = self.runnable(gh)
        self.assertEqual((checks_out, moved, refused), ([("release_published", (REPO, "v1.2.0"))], False, ""))
        self.assertEqual(len(gh.posted), 2)

    def test_a_refused_cut_refuses_the_wait(self):
        _, _, refused = self.runnable(Gh(files={"package.json": json.dumps({"version": "1.1.1"})}))
        self.assertIn("will not cut v1.2.0", refused)


if __name__ == "__main__":
    unittest.main()
