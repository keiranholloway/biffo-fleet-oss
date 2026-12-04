#!/bin/sh
# CI's deny-list guard. Writes $BIFFO_FLEET_DENYLIST_CONTENT to a mode-0600 file under $RUNNER_TEMP,
# names it in $BIFFO_FLEET_DENYLIST (for this step and, through $GITHUB_ENV, later ones) and runs
# consumer/test_denylist_guard.py. With no entries in the content it fails if DENYLIST_REQUIRED=true and
# otherwise says it skipped. Never prints the content.
set -eu

# An entry is any line that is neither blank nor a comment.
if ! printf '%s\n' "${BIFFO_FLEET_DENYLIST_CONTENT:-}" | grep -qv -e '^[[:space:]]*$' -e '^[[:space:]]*#'; then
    if [ "${DENYLIST_REQUIRED:-}" = true ]; then
        echo "deny-list guard FAILED: DENYLIST_REQUIRED=true but the secret BIFFO_FLEET_DENYLIST_CONTENT is empty or has no entries" >&2
        exit 1
    fi
    echo "deny-list guard skipped: no deny-list, and DENYLIST_REQUIRED is not true"
    exit 0
fi

list="${RUNNER_TEMP:?}/denylist.txt"
(
    umask 077
    printf '%s\n' "$BIFFO_FLEET_DENYLIST_CONTENT" > "$list"
)
chmod 600 "$list"
unset BIFFO_FLEET_DENYLIST_CONTENT
echo "BIFFO_FLEET_DENYLIST=$list" >> "${GITHUB_ENV:?}"
export BIFFO_FLEET_DENYLIST="$list"
exec "$(dirname "$0")/test.sh" -v consumer.test_denylist_guard
