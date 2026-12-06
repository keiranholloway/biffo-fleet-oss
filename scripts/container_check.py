#!/usr/bin/env python3
"""Checks run inside the built container image: python3 scripts/container_check.py path/to/Dockerfile

Non-root; the bundled tools are the versions the Dockerfile pins; git can authenticate a push from
GH_TOKEN; no secret is in the image; and self-deploy is off. Needs no network.
"""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

INSTALL = Path("/opt/biffo-fleet")
HOME = Path("/data")
SECRET_NAMES = ("*.pem", "webhook-secret", ".credentials.json", ".env", "hosts.yml")


def check(ok: bool, what: str) -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {what}")
    if not ok:
        raise SystemExit(1)


def output(*args: str, **kwargs) -> str:
    return subprocess.run(args, capture_output=True, text=True, check=True, timeout=60, **kwargs).stdout


def pinned(dockerfile: str, name: str) -> str:
    return re.search(rf"^ARG {name}=(\S+)$", dockerfile, re.M).group(1)


def self_deploy_is_off() -> None:
    """A merged pull request on the fleet's own repo, delivered to this install, deploys nothing."""
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "config.toml"
        cfg.write_text('[repos]\nfleet = "acme/fleet"\n')
        os.environ["BIFFO_FLEET_CONFIG"] = str(cfg)
        from consumer import poll, self_deploy  # noqa: F401 -- the config is read at import

        payload = {"action": "closed", "pull_request": {"merged": True, "base": {"ref": "main"}},
                   "repository": {"full_name": "acme/fleet", "default_branch": "main"}}
        check(self_deploy.is_fleet_merge(payload), "the payload is a merge of the fleet's own repo")
        check(self_deploy.current_link() is None, "there is no `current` release symlink")
        check(not (self_deploy.DEPLOY_DIR / ".git").exists(), "the install is not a git clone")
        outcome = self_deploy.deploy(payload)
        check(outcome == "not-migrated" and not self_deploy.restart_requested(),
              f"self-deploy is off ({outcome}, no restart requested)")


def main(argv: list[str]) -> int:
    dockerfile = Path(argv[0]).read_text()
    # First, before any bundled tool has run and written its own files into HOME.
    found = [str(p) for root in (INSTALL, HOME) for pattern in SECRET_NAMES for p in root.rglob(pattern)]
    check(not found, f"no secret file in the image {found}")
    check(os.getuid() != 0 and os.getgid() != 0, f"runs as non-root (uid {os.getuid()})")
    check(Path(os.environ["HOME"]) == HOME and os.access(HOME, os.W_OK), "HOME is the writable /data volume")
    check(not os.access(INSTALL, os.W_OK), "the install directory is read-only to the fleet user")
    check(os.access(INSTALL / "implementer-transcripts", os.W_OK), "transcripts are written into the volume")

    check(pinned(dockerfile, "CLAUDE_CODE_VERSION") in output("claude", "--version"), "claude is the pinned version")
    check(f"gh version {pinned(dockerfile, 'GH_VERSION')} " in output("gh", "--version"), "gh is the pinned version")
    for package, arg in (("git", "GIT_VERSION"), ("openssl", "OPENSSL_VERSION"), ("tini", "TINI_VERSION")):
        check(output("dpkg-query", "-W", "-f=${Version}", package) == pinned(dockerfile, arg),
              f"{package} is the pinned version")
    check(sys.version_info[:2] == (3, 13), f"Python {sys.version.split()[0]}")

    filled = output("git", "credential", "fill", input="protocol=https\nhost=github.com\n\n",
                    env={**os.environ, "GH_TOKEN": "not-a-real-token", "GIT_TERMINAL_PROMPT": "0"})
    check("password=not-a-real-token" in filled.splitlines(), "git authenticates to github.com from GH_TOKEN")

    self_deploy_is_off()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
