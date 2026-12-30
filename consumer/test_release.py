"""The release pipeline and the public export: tag checks, the export script's exclusions and scans,
and (when a build backend is reachable) a real wheel that installs."""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

from consumer import config

REPO = Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


export_public = load("export_public")
check_release = load("check_release")


class ReleaseCheckTest(unittest.TestCase):
    def test_current_version_is_semver_with_a_changelog_section(self):
        import tomllib
        version = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
        self.assertEqual(check_release.problems(f"v{version}"), [])

    def test_mismatched_or_malformed_tags_fail(self):
        self.assertTrue(check_release.problems("v99.0.0"))
        self.assertTrue(check_release.problems("1.0"))
        self.assertTrue(check_release.problems("latest"))

    def test_workflow_triggers_on_version_tags_and_attaches_both_distributions(self):
        wf = (REPO / ".github" / "workflows" / "release.yml").read_text()
        self.assertIn('tags: ["v*"]', wf)
        self.assertIn("uv build", wf)
        self.assertIn("gh release create", wf)
        self.assertIn("dist/*", wf)

    def test_workflow_checks_the_tag_with_an_interpreter_that_has_tomllib(self):
        workflow = yaml.safe_load((REPO / ".github" / "workflows" / "release.yml").read_text())
        steps = workflow["jobs"]["build"]["steps"]
        runs = [s.get("run", "") for s in steps]
        checks = [r for r in runs if "check_release.py" in r]
        # The runner's own python3 may predate tomllib, so the job brings its interpreter.
        self.assertEqual(checks, ['uv run --no-project --python 3.13 scripts/check_release.py "${GITHUB_REF_NAME}"'])
        before = steps[: runs.index(checks[0])]
        self.assertTrue(any("setup-uv" in s.get("uses", "") for s in before))


class CiDenylistTest(unittest.TestCase):
    """scripts/ci_denylist.sh, CI's deny-list guard step, run from a throwaway tree with a stub test runner."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "scripts").mkdir()
        self.script = self.tmp / "scripts" / "ci_denylist.sh"
        shutil.copy2(REPO / "scripts" / "ci_denylist.sh", self.script)
        runner = self.tmp / "scripts" / "test.sh"
        runner.write_text('#!/bin/sh\necho "RAN $* with $BIFFO_FLEET_DENYLIST"\nexit "${STUB_EXIT:-0}"\n')
        runner.chmod(0o755)
        self.list = self.tmp / "denylist.txt"
        self.github_env = self.tmp / "github-env"

    def run_step(self, **env):
        dropped = ("BIFFO_FLEET_DENYLIST", "BIFFO_FLEET_DENYLIST_CONTENT", "DENYLIST_REQUIRED")
        base = {k: v for k, v in os.environ.items() if k not in dropped}
        base.update(RUNNER_TEMP=str(self.tmp), GITHUB_ENV=str(self.github_env), **env)
        return subprocess.run([str(self.script)], check=False, capture_output=True, text=True, env=base)

    def test_required_and_empty_fails_naming_the_secret(self):
        for content in (None, "", "\n  \n", "# only a comment\n"):
            with self.subTest(content=content):
                extra = {} if content is None else {"BIFFO_FLEET_DENYLIST_CONTENT": content}
                proc = self.run_step(DENYLIST_REQUIRED="true", **extra)
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn("BIFFO_FLEET_DENYLIST_CONTENT", proc.stderr)
                self.assertNotIn("RAN", proc.stdout)

    def test_not_required_and_empty_is_skipped_and_says_so(self):
        for required in ({}, {"DENYLIST_REQUIRED": ""}):
            with self.subTest(required):
                proc = self.run_step(BIFFO_FLEET_DENYLIST_CONTENT="", **required)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("skipped", proc.stdout)
                self.assertNotIn("RAN", proc.stdout)
                self.assertFalse(self.list.exists())
                self.assertFalse(self.github_env.exists())

    def test_with_a_deny_list_the_guard_runs_on_a_private_file_and_nothing_prints_it(self):
        for required in ("true", ""):
            with self.subTest(required=required):
                proc = self.run_step(DENYLIST_REQUIRED=required, BIFFO_FLEET_DENYLIST_CONTENT="# c\nhush-name")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(f"RAN -v consumer.test_denylist_guard with {self.list}", proc.stdout)
                self.assertNotIn("hush-name", proc.stdout + proc.stderr)
                self.assertEqual(self.list.read_text(), "# c\nhush-name\n")
                self.assertEqual(self.list.stat().st_mode & 0o777, 0o600)
                self.assertIn(f"BIFFO_FLEET_DENYLIST={self.list}\n", self.github_env.read_text())

    def test_a_failing_guard_fails_the_step(self):
        proc = self.run_step(BIFFO_FLEET_DENYLIST_CONTENT="hush-name", STUB_EXIT="1")
        self.assertEqual(proc.returncode, 1)

    def test_ci_runs_the_step_and_the_export_uses_its_file(self):
        wf = (REPO / ".github" / "workflows" / "ci.yml").read_text()
        self.assertIn("run: scripts/ci_denylist.sh", wf)
        self.assertIn("secrets.BIFFO_FLEET_DENYLIST_CONTENT", wf)
        self.assertIn("vars.DENYLIST_REQUIRED", wf)
        self.assertIn('[ -n "${BIFFO_FLEET_DENYLIST:-}" ] || skip=--skip-denylist', wf)
        self.assertIn("--public-repo", wf)  # the guide's image name is filled in, or the export fails

    def test_ci_runs_the_step_in_the_required_unit_suite_check(self):
        """`package` is not a required check, so a finding there alone does not block a merge."""
        workflow = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text())
        steps = workflow["jobs"]["unit-suite"]["steps"]
        runs = [s.get("run") for s in steps]
        self.assertIn("scripts/ci_denylist.sh", runs)
        index = runs.index("scripts/ci_denylist.sh")
        self.assertEqual(steps[index]["env"], {
            "BIFFO_FLEET_DENYLIST_CONTENT": "${{ secrets.BIFFO_FLEET_DENYLIST_CONTENT }}",
            "DENYLIST_REQUIRED": "${{ vars.DENYLIST_REQUIRED }}",
        })
        # Neither the checkout nor the guard is limited to pull requests: it also runs on a push to main.
        checkout = next(s for s in steps[:index] if "checkout" in s.get("uses", ""))
        for step in (checkout, steps[index]):
            self.assertEqual(step["if"], "${{ !cancelled() }}")


class ExportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.src = self.tmp / "src"
        (self.src / "docs" / "implementation").mkdir(parents=True)
        (self.src / "docs" / "implementation" / "plan.md").write_text("private plan\n")
        (self.src / "docs" / "index.md").write_text("public\n")
        (self.src / "app.py").write_text("print('hi')\n")
        (self.src / "link.py").symlink_to("app.py")
        git_env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        for cmd in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "x"]):
            subprocess.run(["git", *cmd], cwd=self.src, check=True, env=git_env)
        self.out = self.tmp / "out"

    def test_private_paths_are_excluded_and_the_rest_copied(self):
        findings, _ = export_public.export(self.src, self.out, None, skip_gitleaks=True, skip_denylist=True)
        self.assertEqual(findings, [])
        self.assertFalse((self.out / "docs" / "implementation").exists())
        self.assertTrue((self.out / "docs" / "index.md").is_file())
        self.assertTrue((self.out / "link.py").is_symlink())

    def test_the_public_repo_is_named_in_the_docs_after_the_denylist_scan(self):  # #1263
        (self.src / "docs" / "index.md").write_text("docker pull ghcr.io/PUBLIC_OWNER/PUBLIC_REPO:latest\n")
        subprocess.run(["git", "commit", "-qam", "y"], cwd=self.src, check=True, env={
            **os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})
        (self.tmp / "deny.txt").write_text("hush-owner\n")  # the owner's login may be deny-listed
        findings, _ = export_public.export(self.src, self.out, self.tmp / "deny.txt", skip_gitleaks=True,
                                           public_repo="Hush-Owner/Fleet")
        self.assertEqual(findings, [])
        self.assertEqual((self.out / "docs" / "index.md").read_text(), "docker pull ghcr.io/hush-owner/fleet:latest\n")
        self.assertIn("PUBLIC_OWNER/PUBLIC_REPO", (self.src / "docs" / "index.md").read_text())

    def test_docs_naming_the_image_without_a_public_repo_are_a_finding(self):  # #1263
        (self.src / "docs" / "index.md").write_text("ghcr.io/PUBLIC_OWNER/PUBLIC_REPO\n")
        subprocess.run(["git", "commit", "-qam", "y"], cwd=self.src, check=True, env={
            **os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})
        findings, _ = export_public.export(self.src, self.out, None, skip_gitleaks=True, skip_denylist=True)
        self.assertEqual(len(findings), 1)
        self.assertIn("pass --public-repo", findings[0])

    def test_denylist_hit_is_a_finding_without_the_matched_text(self):
        (self.tmp / "deny.txt").write_text("# names\nPUBLIC\n")
        findings, notes = export_public.export(self.src, self.out, self.tmp / "deny.txt", skip_gitleaks=True)
        self.assertEqual(findings, ["docs/index.md:1: deny-list line 2"])
        self.assertIn("M6 guard ran", notes)

    def test_missing_denylist_is_a_finding(self):
        findings, notes = export_public.export(self.src, self.out, None, skip_gitleaks=True)
        self.assertTrue(any("no deny-list" in f for f in findings), findings)
        self.assertNotIn("M6 guard ran", notes)

    def test_unreadable_or_empty_denylist_is_a_finding(self):
        (self.tmp / "empty.txt").write_text("# nothing yet\n")
        for n, path in enumerate((self.tmp / "absent.txt", self.tmp / "empty.txt")):
            with self.subTest(path.name):
                findings, _ = export_public.export(self.src, self.tmp / f"out{n}", path, skip_gitleaks=True)
                self.assertTrue(any(f.startswith("M6 guard:") for f in findings), findings)

    def test_the_opt_out_is_reported_as_skipped(self):
        findings, notes = export_public.export(self.src, self.out, None, skip_gitleaks=True, skip_denylist=True)
        self.assertEqual(findings, [])
        self.assertIn("M6 guard skipped (--skip-denylist)", notes)

    def test_command_exits_non_zero_without_a_denylist_unless_opted_out(self):
        env = {k: v for k, v in os.environ.items() if k != export_public.ENV_DENYLIST}
        env["BIFFO_FLEET_PUBLIC_REPO"] = "example-owner/biffo-fleet"  # the repo's own docs name the image
        script = str(REPO / "scripts" / "export_public.py")
        for n, (extra, code) in enumerate((([], 1), (["--skip-denylist"], 0))):
            with self.subTest(extra=extra):
                proc = subprocess.run([sys.executable, script, str(self.tmp / f"cli{n}"), "--skip-gitleaks", *extra],
                                      check=False, capture_output=True, text=True, env=env)
                self.assertEqual(proc.returncode, code, proc.stderr)

    def commit(self, rel, text):
        path = self.src / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        subprocess.run(["git", "add", rel], cwd=self.src, check=True)

    def test_allow_list_is_replaced_and_the_source_left_alone(self):
        self.commit("enabled-repos.txt", "secret-org/secret-repo\n")
        (self.tmp / "deny.txt").write_text("secret-org\n")
        findings, _ = export_public.export(self.src, self.out, self.tmp / "deny.txt", skip_gitleaks=True)
        self.assertEqual(findings, [])
        self.assertNotIn("secret", (self.out / "enabled-repos.txt").read_text())
        self.assertEqual((self.src / "enabled-repos.txt").read_text(), "secret-org/secret-repo\n")

    def test_a_denied_identifier_in_the_exported_allow_list_is_a_finding(self):
        self.commit("enabled-repos.txt", "secret-org/secret-repo\n")
        (self.tmp / "deny.txt").write_text("owner/repo\n")  # a string the shipped example itself carries
        findings, _ = export_public.export(self.src, self.out, self.tmp / "deny.txt", skip_gitleaks=True)
        self.assertTrue(any(f.startswith("enabled-repos.txt:") for f in findings), findings)

    def test_exported_workflows_are_pinned_to_github_hosted_runners(self):
        source = "jobs:\n  a:\n    runs-on: ${{ vars.RUNNER_LABEL || 'ubuntu-latest' }}\n"
        self.commit(".github/workflows/ci.yml", source)
        findings, _ = export_public.export(self.src, self.out, None, skip_gitleaks=True, skip_denylist=True)
        self.assertEqual(findings, [])
        self.assertEqual((self.out / ".github/workflows/ci.yml").read_text(), "jobs:\n  a:\n    runs-on: ubuntu-latest\n")
        self.assertEqual((self.src / ".github/workflows/ci.yml").read_text(), source)

    def test_any_other_runner_in_an_exported_workflow_is_a_finding(self):
        for n, value in enumerate(("self-hosted", "[self-hosted, linux]", "${{ vars.OTHER }}", "my-runners", "")):
            with self.subTest(value=value):
                self.commit(".github/workflows/ci.yml", f"jobs:\n  a:\n    runs-on: {value}\n")
                findings, _ = export_public.export(self.src, self.tmp / f"out{n}", None,
                                                   skip_gitleaks=True, skip_denylist=True)
                self.assertEqual(findings, [".github/workflows/ci.yml:3: workflow does not pin a GitHub-hosted runner"])

    def test_a_secret_is_a_gitleaks_finding(self):
        if not shutil.which("gitleaks"):
            self.skipTest("gitleaks not installed")
        token = "ghp_" + "R7kQ2xVn9LmB4tYw1ZcD8eFg3HjP6sUa0XoN"
        (self.src / "creds.txt").write_text(f"GITHUB_TOKEN={token}\n")
        subprocess.run(["git", "add", "creds.txt"], cwd=self.src, check=True)
        findings, _ = export_public.export(self.src, self.out, None, skip_denylist=True)
        self.assertTrue(any(f.startswith("gitleaks:") for f in findings), findings)

    def test_non_empty_output_directory_is_refused(self):
        self.out.mkdir()
        (self.out / "x").write_text("x")
        findings, _ = export_public.export(self.src, self.out, None, skip_gitleaks=True, skip_denylist=True)
        self.assertTrue(findings)

    def test_private_path_matching(self):
        self.assertTrue(export_public.is_private("docs/implementation/a.md"))
        self.assertFalse(export_public.is_private("docs/implementations.md"))


class CurrentTreeExportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.out = Path(tmp.name) / "out"
        cls.live_list = (REPO / "enabled-repos.txt").read_bytes()
        cls.findings, _ = export_public.export(REPO, cls.out, None, skip_gitleaks=not shutil.which("gitleaks"),
                                               skip_denylist=True, public_repo="example-owner/biffo-fleet")

    def test_current_tree_exports_with_zero_findings(self):
        self.assertEqual(self.findings, [])

    def test_exported_allow_list_enables_nothing_and_names_no_real_repo(self):
        exported = self.out / "enabled-repos.txt"
        self.assertEqual(config.parse_repo_file(exported), frozenset())
        for repo in config.parse_repo_file(REPO / "enabled-repos.txt"):
            self.assertNotIn(repo, exported.read_text())

    def test_this_repos_allow_list_is_unchanged(self):
        self.assertEqual((REPO / "enabled-repos.txt").read_bytes(), self.live_list)

    def test_no_exported_workflow_can_reach_a_self_hosted_runner(self):
        workflows = list((self.out / ".github" / "workflows").iterdir())
        self.assertTrue(workflows)
        for path in workflows:
            with self.subTest(path.name):
                text = path.read_text()
                self.assertNotIn("RUNNER_LABEL", text)
                self.assertNotIn("self-hosted", text)

    def test_no_exported_file_carries_a_live_webhook_url(self):
        # A real API Gateway id is ten lower-case alphanumerics; the docs' examples are not.
        live = re.compile(r"https://(?!abc123\.)[a-z0-9]{10}\.execute-api\.")
        found = [str(p.relative_to(self.out)) for p in self.out.rglob("*")
                 if p.is_file() and live.search(p.read_text(errors="ignore"))]
        self.assertEqual(found, [])


class WheelBuildTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("uv") and os.environ.get("BIFFO_FLEET_TEST_BUILD"),
                         "set BIFFO_FLEET_TEST_BUILD=1 (needs uv and network) to build a wheel")
    def test_built_wheel_installs_and_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            subprocess.run(["uv", "build", "--out-dir", str(tmp / "dist"), str(REPO)], check=True, capture_output=True)
            wheel = next((tmp / "dist").glob("*.whl"))
            subprocess.run(["uv", "venv", "-q", str(tmp / "venv")], check=True)
            subprocess.run(["uv", "pip", "install", "-q", "--python", str(tmp / "venv"), str(wheel)], check=True)
            out = subprocess.run([str(tmp / "venv" / "bin" / "biffo-fleet"), "--help"], check=False, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            # -I and a cwd outside the clone: only the installed wheel can satisfy the import.
            out = subprocess.run([str(tmp / "venv" / "bin" / "python"), "-I", "-c", "import consumer.poll"],
                                 cwd=tmp, check=False, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            # The documented copy of the AWS ingress module, run as written, from the installed wheel alone.
            docs = (REPO / "docs" / "operating" / "install.md").read_text()
            block = next(b for b in re.findall(r"```sh\n(.*?)```", docs, re.DOTALL) if "~/biffo-fleet-ingress" in b)
            copy = "".join(line + "\n" for line in block.splitlines() if not line.startswith("terraform "))
            home = tmp / "home"
            home.mkdir()
            subprocess.run(["sh", "-ec", copy], cwd=tmp, check=True, capture_output=True,
                           env={**os.environ, "HOME": str(home), "PATH": f"{tmp / 'venv' / 'bin'}:{os.environ['PATH']}"})
            module = home / "biffo-fleet-ingress" / "deploy" / "terraform"
            for path in (REPO / "deploy" / "terraform").glob("*.tf"):
                self.assertEqual((module / path.name).read_bytes(), path.read_bytes(), path.name)
            self.assertTrue((module / ".terraform.lock.hcl").is_file())
            read = re.findall(r'file\("\$\{path\.module\}/([^"]+)"\)', (module / "main.tf").read_text())
            self.assertTrue(read)
            for rel in read:
                self.assertEqual((module / rel).read_bytes(), (REPO / "deploy" / "terraform" / rel).read_bytes(), rel)


class PublishWorkflowTest(unittest.TestCase):
    """release.yml publishes only when the repository variable enables it, with pinned actions and
    per-job permissions."""

    GATE = "PUBLISH_RELEASES"

    @classmethod
    def setUpClass(cls):
        cls.text = (REPO / ".github" / "workflows" / "release.yml").read_text()
        cls.wf = yaml.safe_load(cls.text)
        cls.jobs = cls.wf["jobs"]

    def runs(self, job, ref, variables):
        """Evaluate a job's `if` as GitHub would. Only the terms this workflow may use are understood."""
        condition = self.jobs[job].get("if")
        if condition is None:
            return True
        results = []
        for term in condition.strip().removeprefix("${{").removesuffix("}}").split("&&"):
            term = term.strip()
            if term == "startsWith(github.ref, 'refs/tags/')":
                results.append(ref.startswith("refs/tags/"))
            elif term == f"vars.{self.GATE} == 'true'":
                results.append(variables.get(self.GATE, "") == "true")  # an unset variable is empty
            else:
                self.fail(f"job {job}: unrecognised condition {term!r}")
        return all(results)

    def publishing_jobs(self):
        """The jobs able to publish: those holding a registry or an OIDC permission."""
        return {name for name, job in self.jobs.items()
                if {"packages", "id-token"} & set(job.get("permissions", {}))}

    def test_publishing_is_skipped_when_the_variable_is_unset(self):
        self.assertEqual(self.publishing_jobs(), {"image", "pypi"})
        for job in self.publishing_jobs():
            for variables in ({}, {self.GATE: ""}, {self.GATE: "false"}):
                with self.subTest(job=job, variables=variables):
                    self.assertFalse(self.runs(job, "refs/tags/v1.0.0", variables))
            with self.subTest(job=job, variables="enabled"):
                self.assertTrue(self.runs(job, "refs/tags/v1.0.0", {self.GATE: "true"}))
                self.assertFalse(self.runs(job, "refs/heads/main", {self.GATE: "true"}))

    def test_nothing_outside_the_gated_jobs_can_publish(self):
        for name, job in self.jobs.items():
            if name in self.publishing_jobs():
                continue
            with self.subTest(name):
                steps = yaml.safe_dump(job["steps"])
                for marker in ("docker login", "docker push", "publish_image", "pypi-publish", "twine", "uv publish"):
                    self.assertNotIn(marker, steps)

    def test_each_job_has_only_the_permissions_it_needs_and_no_stored_token(self):
        self.assertEqual(self.wf["permissions"], {})
        self.assertEqual({name: job["permissions"] for name, job in self.jobs.items()}, {
            "build": {"contents": "read"},
            "release": {"contents": "write"},
            "image": {"contents": "read", "packages": "write"},
            "pypi": {"id-token": "write"},
        })
        self.assertEqual(self.jobs["pypi"]["environment"], "pypi")
        self.assertNotIn("secrets.", self.text)

    def test_every_action_is_pinned_to_a_commit_sha(self):
        used = re.findall(r"^\s*(?:- )?uses:\s*(\S+)", self.text, re.MULTILINE)
        self.assertTrue(used)
        for action in used:
            self.assertRegex(action, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")


class PublishImageTest(unittest.TestCase):
    """scripts/publish_image.sh against a stub `docker` that only records its arguments."""

    def publish(self, tag, **env):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "docker.log"
            stub = Path(tmp) / "docker"
            stub.write_text('#!/bin/sh\necho "$*" >> "$DOCKER_LOG"\n[ "$1" != "${FAIL_ON:-}" ]\n')
            stub.chmod(0o755)
            proc = subprocess.run(
                [str(REPO / "scripts" / "publish_image.sh"), "ghcr.io/Acme/Fleet", tag], cwd=REPO,
                check=False, capture_output=True, text=True,
                env={**os.environ, "PATH": f"{tmp}:{os.environ['PATH']}", "DOCKER_LOG": str(log), **env})
            return proc.returncode, log.read_text().splitlines()

    def pushed(self, calls):
        return [c.removeprefix("push ") for c in calls if c.startswith("push ")]

    def test_a_release_is_tagged_with_the_version_and_latest(self):
        code, calls = self.publish("v1.2.3")
        self.assertEqual(code, 0)
        self.assertEqual(self.pushed(calls), ["ghcr.io/acme/fleet:1.2.3", "ghcr.io/acme/fleet:latest"])

    def test_a_prerelease_does_not_move_latest(self):
        code, calls = self.publish("v1.2.3-rc.1")
        self.assertEqual(code, 0)
        self.assertEqual(self.pushed(calls), ["ghcr.io/acme/fleet:1.2.3-rc.1"])
        self.assertFalse([c for c in calls if "latest" in c])

    def test_nothing_is_pushed_when_the_image_does_not_build_or_run(self):
        for step in ("build", "run"):
            with self.subTest(step):
                code, calls = self.publish("v1.2.3", FAIL_ON=step)
                self.assertNotEqual(code, 0)
                self.assertEqual(self.pushed(calls), [])


if __name__ == "__main__":
    unittest.main()
