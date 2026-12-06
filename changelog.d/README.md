# Changelog fragments

Do not add entries to `CHANGELOG.md`: every pull request would edit the same lines, and any two open
ones would conflict. CI (`scripts/check_changelog_edit.py`, in the `unit-suite` check) fails a pull
request that edits it, unless it is a release. Add a file here instead, one per pull request:

    changelog.d/<issue>.<added|changed|fixed>.md

For example `changelog.d/123.fixed.md`. Its content is the entry as it should read in the changelog, a
markdown list without headings:

    - A usage limit no longer erases the recorded earlier failure.

If that name is already taken (a second pull request for the same issue), add a suffix:
`123-followup.fixed.md`. At release, `scripts/gather_changelog.py` moves the fragments into
`CHANGELOG.md` and deletes them; see `docs/operating/releasing.md`.
