# Releasing

Versions are [semantic](https://semver.org/): `MAJOR.MINOR.PATCH`, with an optional `-prerelease`
suffix. `project.version` in `pyproject.toml` is the single source, and `CHANGELOG.md` has a
`## [version]` section for every release.

## Cutting a release

1. Move the `Unreleased` entries in `CHANGELOG.md` under a new `## [X.Y.Z]` heading and set
   `project.version` to `X.Y.Z`. Merge that.
2. Tag the merge commit and push the tag: `git tag vX.Y.Z && git push origin vX.Y.Z`.

The `Release` workflow then checks the tag against `pyproject.toml` and the changelog
(`scripts/check_release.py`), builds the sdist and wheel, installs the wheel into a fresh virtualenv
and runs `biffo-fleet --help`, and attaches both files to a GitHub release. Tags containing a `-`
are marked as pre-releases. CI's `release-build` job runs the same build on every pull request.

## The public export

`python3 scripts/export_public.py OUT_DIR` writes the tree for the fresh-history public repository:
every tracked file except the private-only paths (`docs/implementation/`, `design/implementation/`,
`implementer-transcripts/`, `.local/`). In the exported tree `enabled-repos.txt` is replaced by a
neutral example that enables nothing, and the workflows run on GitHub-hosted runners only; this
repo's own files are not changed. It then runs a gitleaks secret scan and the deny-list guard
(`--denylist FILE` or `$BIFFO_FLEET_DENYLIST`, kept outside the repo) and exits non-zero on any
finding. A missing deny-list is an error: `--skip-denylist` opts out explicitly, as `--skip-gitleaks`
does for the secret scan.

CI's `export` job runs the deny-list guard (`consumer/test_denylist_guard.py`) and then the export on
every pull request and every push to `main`. The deny-list comes from the Actions secret
`BIFFO_FLEET_DENYLIST_CONTENT`. In a repository that must have it, set the repository variable
`DENYLIST_REQUIRED=true`; the job then fails if the secret is empty:

```sh
gh secret set BIFFO_FLEET_DENYLIST_CONTENT --repo OWNER/REPO < ~/.config/biffo-fleet/denylist.txt
gh variable set DENYLIST_REQUIRED --repo OWNER/REPO --body true
```

Without the secret or the variable (a fork, for example) the guard is skipped and the export runs with
`--skip-denylist`, so run the export with the deny-list before publishing. The secret is a copy: set it
again after changing your deny-list.
