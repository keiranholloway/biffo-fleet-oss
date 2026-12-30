#!/usr/bin/env python3
"""Produce the tree for the fresh-history public repository, and fail on any finding.

    python3 scripts/export_public.py OUT_DIR [--denylist FILE] [--skip-denylist] [--skip-gitleaks]

Copies every tracked file (`git ls-files`) except the private-only paths in PRIVATE_PATHS into OUT_DIR
(which must not exist or be empty). Two things are rewritten on the way out, leaving this repo's own
files alone: enabled-repos.txt is replaced by a neutral example that enables nothing, and the workflows'
configurable runner becomes the GitHub-hosted `ubuntu-latest`. It then scans the result:

  * the M6 guard: no identifier from the deny-list appears in a copied file's content or path. The
    deny-list is `--denylist FILE` or `$BIFFO_FLEET_DENYLIST`, kept outside the repo. A missing,
    unreadable or empty deny-list is an error, so a release can never go out unscanned;
    `--skip-denylist` is the explicit opt-out for environments without it (a fork's CI).
  * gitleaks: `gitleaks detect --no-git` over OUT_DIR. A missing `gitleaks` is an error, so a scan can
    never be silently skipped; `--skip-gitleaks` is the explicit opt-out for environments without it.
  * every exported `runs-on:` names a GitHub-hosted runner, and no exported workflow mentions
    `RUNNER_LABEL` or `self-hosted`.
  * the exported tree must not contain a symlink that points outside it or at an excluded path.

After the scans, `--public-repo OWNER/REPO` (or `$BIFFO_FLEET_PUBLIC_REPO`) is written, in lower case, in
place of PUBLIC_REPO_MARKER in the exported docs, so the public guide names its own published image. It is
filled in after the deny-list scan because the owner's login may be deny-listed: the value comes from the
command line, never from this repo's files. Docs that use the marker without a --public-repo are a finding.

Exit 0 only with zero findings. A finding names the file and line, never the matched text. Stdlib only.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Paths that exist in this repo for the owner and never ship. A trailing slash is a directory prefix.
PRIVATE_PATHS = (
    "docs/implementation/",
    "design/implementation/",
    "implementer-transcripts/",
    ".local/",
)
ENV_DENYLIST = "BIFFO_FLEET_DENYLIST"

# Files whose content here is the owner's own: the export writes this text in their place.
PUBLIC_REPLACEMENTS = {
    "enabled-repos.txt": """\
# The allow-list of repos biffo-fleet acts on, used when your config names neither `[repos] enabled`
# nor `[repos] enabled_file`. See consumer/repos.py -- poll.py refuses to dispatch anything for a repo
# not listed. One owner/repo per line; # starts a comment. As shipped, nothing is enabled.
#
# Enabling a repo here is only half the work: it also needs a GitHub webhook pointing at your ingress
# endpoint -- see webhook/README.md.
#
# owner/repo
""",
}
WORKFLOW_DIR = ".github/workflows/"
# This repo picks its runner through a repository variable; the public tree is pinned to GitHub-hosted.
CONFIGURABLE_RUNNER = re.compile(r"\$\{\{\s*vars\.RUNNER_LABEL\s*\|\|\s*'(ubuntu-latest)'\s*\}\}")
GITHUB_HOSTED = re.compile(r"(ubuntu|windows|macos)-(latest|\d+(\.\d+)?)")


PUBLIC_REPO_MARKER = "PUBLIC_OWNER/PUBLIC_REPO"
PUBLIC_REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")


def is_doc(rel: str) -> bool:
    return rel.endswith(".md")


def fill_public_repo(out: Path, files: list[str], public_repo: str | None) -> list[str]:
    """Write the public repo's name in place of the marker in the exported docs; return findings."""
    marked = [rel for rel in files if is_doc(rel) and not (out / rel).is_symlink()
              and PUBLIC_REPO_MARKER in (out / rel).read_text()]
    if not marked:
        return []
    if not public_repo:
        return [f"{rel}:0: names the published image ({PUBLIC_REPO_MARKER}): pass --public-repo OWNER/REPO"
                for rel in marked]
    if not PUBLIC_REPO.fullmatch(public_repo):
        return [f"--public-repo {public_repo!r} is not OWNER/REPO"]
    for rel in marked:
        path = out / rel
        path.write_text(path.read_text().replace(PUBLIC_REPO_MARKER, public_repo.lower()))
    return []


def is_private(rel: str) -> bool:
    return any(rel.startswith(p) if p.endswith("/") else rel == p for p in PRIVATE_PATHS)


def tracked_files(root: Path) -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, text=True, check=True).stdout
    return [f for f in out.split("\0") if f]


def export_tree(root: Path, out: Path) -> list[str]:
    """Copy the non-private tracked files; return the relative paths copied."""
    copied = []
    for rel in tracked_files(root):
        if is_private(rel):
            continue
        src = root / rel
        if not (src.is_file() or src.is_symlink()):
            continue
        dst = out / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            os.symlink(os.readlink(src), dst)
        elif rel in PUBLIC_REPLACEMENTS:
            dst.write_text(PUBLIC_REPLACEMENTS[rel])
        else:
            shutil.copy2(src, dst)
            if rel.startswith(WORKFLOW_DIR):
                dst.write_bytes(CONFIGURABLE_RUNNER.sub(r"\1", dst.read_bytes().decode()).encode())
        copied.append(rel)
    return copied


def check_symlinks(out: Path, files: list[str]) -> list[str]:
    findings = []
    base = out.resolve()
    for rel in files:
        p = out / rel
        if p.is_symlink() and (not p.exists() or base not in p.resolve().parents):
            findings.append(f"{rel}:0: symlink does not resolve inside the exported tree")
    return findings


def check_runners(out: Path, files: list[str]) -> list[str]:
    """Fail closed: any `runs-on:` that is not a literal GitHub-hosted label is a finding."""
    findings = []
    for rel in files:
        if not rel.startswith(WORKFLOW_DIR) or (out / rel).is_symlink():
            continue
        for lineno, line in enumerate((out / rel).read_text().splitlines(), 1):
            key, sep, value = line.strip().partition("runs-on:")
            hosted = not sep or key or GITHUB_HOSTED.fullmatch(value.strip())
            if not hosted or "RUNNER_LABEL" in line or "self-hosted" in line:
                findings.append(f"{rel}:{lineno}: workflow does not pin a GitHub-hosted runner")
    return findings


def load_denylist(path: Path) -> list[tuple[int, str]]:
    out = []
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        entry = raw.strip()
        if entry and not entry.startswith("#"):
            out.append((n, entry.lower()))
    return out


def scan_denylist(out: Path, files: list[str], denylist: list[tuple[int, str]]) -> list[str]:
    """Same rules as consumer/test_denylist_guard.py, over the exported tree."""
    exempt = {"CODEOWNERS"}
    findings = []
    for rel in files:
        if rel in exempt:
            continue
        lowered_path = rel.lower()
        findings += [f"{rel}:0: deny-list line {n}" for n, ident in denylist if ident in lowered_path]
        path = out / rel
        if path.is_symlink() or not path.is_file():
            continue
        try:
            text = path.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            lowered = line.lower()
            findings += [f"{rel}:{lineno}: deny-list line {n}" for n, ident in denylist if ident in lowered]
    return findings


def run_gitleaks(out: Path) -> list[str]:
    exe = shutil.which("gitleaks")
    if not exe:
        return ["gitleaks: not installed (install it, or pass --skip-gitleaks to opt out explicitly)"]
    proc = subprocess.run(
        [exe, "detect", "--no-git", "--source", str(out), "--redact", "--no-banner", "--exit-code", "1"],
        check=False, capture_output=True, text=True)
    if proc.returncode == 0:
        return []
    detail = (proc.stdout + proc.stderr).strip().splitlines()
    return [f"gitleaks: exit {proc.returncode}"] + [f"gitleaks: {line}" for line in detail[-40:]]


def run_denylist(out: Path, files: list[str], path: Path | None) -> tuple[list[str], list[str]]:
    """Return (findings, notes). No usable deny-list is itself a finding."""
    opt_out = "or pass --skip-denylist to opt out explicitly"
    if path is None:
        return [f"M6 guard: no deny-list (pass --denylist or set ${ENV_DENYLIST}, {opt_out})"], []
    try:
        denylist = load_denylist(path)
    except (OSError, UnicodeDecodeError):
        return [f"M6 guard: cannot read the deny-list (fix it, {opt_out})"], []
    if not denylist:
        return [f"M6 guard: the deny-list has no entries (fill it, {opt_out})"], []
    return scan_denylist(out, files, denylist), ["M6 guard ran"]


def export(root: Path, out: Path, denylist_path: Path | None, skip_gitleaks: bool = False,
           skip_denylist: bool = False, public_repo: str | None = None) -> tuple[list[str], list[str]]:
    """Return (findings, notes). Zero findings means the exported tree is releasable."""
    if out.exists() and any(out.iterdir()):
        return [f"{out}: output directory is not empty"], []
    out.mkdir(parents=True, exist_ok=True)
    files = export_tree(root, out)
    findings = check_symlinks(out, files) + check_runners(out, files)
    notes = [f"exported {len(files)} files to {out}"]
    if skip_denylist:
        notes.append("M6 guard skipped (--skip-denylist)")
    else:
        denied, ran = run_denylist(out, files, denylist_path)
        findings += denied
        notes += ran
    if skip_gitleaks:
        notes.append("gitleaks skipped (--skip-gitleaks)")
    else:
        findings += run_gitleaks(out)
        notes.append("gitleaks ran")
    findings += fill_public_repo(out, files, public_repo)  # after the scans: see the module docstring
    return findings, notes


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out", type=Path, help="directory to write the public tree to (must be empty or absent)")
    ap.add_argument("--denylist", type=Path, default=None, help=f"deny-list file (default ${ENV_DENYLIST})")
    ap.add_argument("--skip-denylist", action="store_true")
    ap.add_argument("--skip-gitleaks", action="store_true")
    ap.add_argument("--public-repo", default=os.environ.get("BIFFO_FLEET_PUBLIC_REPO"),
                    help="OWNER/REPO of the public repository, named in the docs (default $BIFFO_FLEET_PUBLIC_REPO)")
    args = ap.parse_args(argv)
    dl = args.denylist or (Path(os.path.expanduser(os.environ[ENV_DENYLIST])) if os.environ.get(ENV_DENYLIST) else None)
    findings, notes = export(ROOT, args.out, dl, args.skip_gitleaks, args.skip_denylist, args.public_repo)
    for n in notes:
        print(n)
    for f in findings:
        print(f"FINDING {f}", file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
