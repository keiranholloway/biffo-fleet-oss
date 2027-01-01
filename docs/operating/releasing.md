# Releasing

Versions are [semantic](https://semver.org/): `MAJOR.MINOR.PATCH`, with an optional `-prerelease`
suffix. `project.version` in `pyproject.toml` is the single source, and `CHANGELOG.md` has a
`## [version]` section for every release.

Changes record their changelog entry in their own file, `changelog.d/<issue>.<added|changed|fixed>.md`
(see `changelog.d/README.md`), so that open pull requests do not conflict in `CHANGELOG.md`. CI's
`unit-suite` check fails a pull request that edits `CHANGELOG.md`, unless it adds the section for its
own `project.version`, as the release pull request below does (`scripts/check_changelog_edit.py`).

## Cutting a release

1. Run `python3 scripts/gather_changelog.py X.Y.Z`. It gathers the fragments in `changelog.d/`, and
   anything listed under `Unreleased`, into a new `## [X.Y.Z]` section of `CHANGELOG.md` and deletes
   the fragments. Set `project.version` to `X.Y.Z`, check the result with
   `python3 scripts/check_release.py vX.Y.Z`. If an operator has to do something, or will see the fleet behave
   differently, add the version to [Notes for particular versions](container.md#notes-for-particular-versions).
   Merge that.
2. Tag the merge commit and push the tag: `git tag vX.Y.Z && git push origin vX.Y.Z`.

The `Release` workflow then checks the tag against `pyproject.toml` and the changelog
(`scripts/check_release.py`), builds the sdist and wheel, installs the wheel into a fresh virtualenv
and runs `biffo-fleet --help`, and attaches both files to a GitHub release. Tags containing a `-`
are marked as pre-releases. CI's `package` job runs the same build on every pull request.

With [publishing enabled](#one-time-setup-for-publishing), the same tag also publishes:

| Job | Publishes |
|---|---|
| `image` | `ghcr.io/OWNER/REPO:X.Y.Z` (`linux/amd64`), and `:latest` unless the version is a pre-release |
| `pypi` | the sdist and wheel, as the project `biffo-fleet` on PyPI |

Without the repository variable `PUBLISH_RELEASES=true` both jobs show as skipped and nothing leaves
the repository but the GitHub release. Leave it unset in the private repository. `workflow_dispatch`
never publishes unless it is run on a tag with publishing enabled.

`latest` follows the tag pushed last, so after releasing a patch for an older line, point it back
([Moving `latest`](#moving-latest)). A version can be published to PyPI only once: if one publishing
job fails, fix the cause and re-run the failed job only. If the code must change, release a new version.

## One-time setup for publishing

The owner does this once, for the public repository. No token is stored anywhere: PyPI uses
[trusted publishing](https://docs.pypi.org/trusted-publishers/), and GHCR uses the workflow's own
`GITHUB_TOKEN`.

1. **GitHub environment.** In the repository's Settings, Environments, create an environment named
   `pypi`. Restrict its deployment branches and tags to the tag pattern `v*`, and add yourself as a
   required reviewer if each PyPI upload should wait for your approval. Also limit who can create
   `v*` tags (Settings, Rules, Rulesets).
2. **PyPI.** Sign in to [pypi.org](https://pypi.org/) with two-factor authentication on. Under
   Your account, Publishing, add a *pending publisher* for GitHub with:

    | Field | Value |
    |---|---|
    | PyPI project name | `biffo-fleet` |
    | Owner | the public repository's owner |
    | Repository name | the public repository's name |
    | Workflow name | `release.yml` |
    | Environment name | `pypi` |

    A pending publisher does not reserve the name. The first release creates the project.
3. **Enable publishing.**

    ```sh
    gh variable set PUBLISH_RELEASES --repo OWNER/REPO --body true
    ```

4. **GHCR, after the first release.** GitHub creates the package on the first push, private. On the
   package's page open Package settings, and under Danger Zone change its visibility to **Public**
   (this cannot be undone). Check there that the package is linked to the repository and that the
   repository has the *Write* role under Manage Actions access. If a package of that name already
   exists, grant that access before releasing.
5. **Check** from a machine that is not signed in:

    ```sh
    docker pull ghcr.io/OWNER/REPO:X.Y.Z
    pip install biffo-fleet==X.Y.Z
    ```

To stop publishing, `gh variable delete PUBLISH_RELEASES --repo OWNER/REPO`.

## Withdrawing a bad release

Never move or reuse a version tag, and never reuse a version number. Withdraw the bad version, then
release a fixed one with a higher number. If the release exposed a secret, revoke or rotate it first:
withdrawing does not recall copies already downloaded.

1. **PyPI: yank it.** On pypi.org open the project, Manage, Releases, then the version's Options,
   **Yank**, and give a reason. Installers then skip it unless someone pins that exact version.
   Deleting the release instead breaks pinned installs, and its filenames can never be uploaded again.
2. **GHCR: move `latest`, then delete the version.** First [move `latest`](#moving-latest) to the
   last good version. Then on the package's page open Package settings, Manage versions, and delete
   the bad version. Deleting a version removes every tag on it, so check that `latest` is no longer
   among them. GitHub refuses to delete a much-downloaded public version; ask GitHub Support.
3. **GitHub release: mark or remove it.**

    ```sh
    gh release edit vX.Y.Z --repo OWNER/REPO --draft            # hide it, keeping the files
    gh release delete vX.Y.Z --repo OWNER/REPO                  # or remove it; the tag stays
    ```

4. **Tell users.** Note the withdrawal and the reason in a changelog fragment
   (`changelog.d/<issue>.changed.md`), so the next release records it. Running containers and
   installs are not changed: they need the fixed or previous version.

### Moving `latest`

From a machine signed in to GHCR with a token that has `write:packages`
(`docker login ghcr.io`), where `GOOD` is the last good version:

```sh
docker pull ghcr.io/OWNER/REPO:GOOD
docker tag ghcr.io/OWNER/REPO:GOOD ghcr.io/OWNER/REPO:latest
docker push ghcr.io/OWNER/REPO:latest
```

If there is no good version yet, deleting the bad one leaves no `latest`.

## The public export

`python3 scripts/export_public.py OUT_DIR --public-repo OWNER/REPO` writes the tree for the fresh-history
public repository (`OWNER/REPO` is that repository, also read from `$BIFFO_FLEET_PUBLIC_REPO`):
every tracked file except the private-only paths (`docs/implementation/`, `design/implementation/`,
`implementer-transcripts/`, `.local/`). In the exported tree `enabled-repos.txt` is replaced by a
neutral example that enables nothing, and the workflows run on GitHub-hosted runners only; this
repo's own files are not changed. It then runs a gitleaks secret scan and the deny-list guard
(`--denylist FILE` or `$BIFFO_FLEET_DENYLIST`, kept outside the repo) and exits non-zero on any
finding. A missing deny-list is an error: `--skip-denylist` opts out explicitly, as `--skip-gitleaks`
does for the secret scan. After the scans it writes `OWNER/REPO`, in lower case, in place of
`keiranholloway/biffo-fleet-oss` in the exported docs, so the public install guide names its own image; it is
filled in after the deny-list scan because the owner's login may be deny-listed.

CI runs the deny-list guard (`consumer/test_denylist_guard.py`) on every pull request and every push to
`main`, in the `unit-suite` job, so that a finding blocks the merge where `unit-suite` is a required
check. The `package` job runs the guard again and then the export. The deny-list comes from the Actions
secret `BIFFO_FLEET_DENYLIST_CONTENT`. In a repository that must have it, set the repository variable
`DENYLIST_REQUIRED=true`; both jobs then fail if the secret is empty:

```sh
gh secret set BIFFO_FLEET_DENYLIST_CONTENT --repo OWNER/REPO < ~/.config/biffo-fleet/denylist.txt
gh variable set DENYLIST_REQUIRED --repo OWNER/REPO --body true
```

Without the secret or the variable (a fork, for example) the guard is skipped and the export runs with
`--skip-denylist`, so run the export with the deny-list before publishing. The secret is a copy: set it
again after changing your deny-list.
