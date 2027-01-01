#!/bin/sh
# Build the documented derived images on a built image (CI job `container`), from the repository root:
#   scripts/container_derived_ci.sh IMAGE
# Each Dockerfile is read from its guide and built as written, with only the image's name in `FROM` changed:
# "Extra tools" in docs/operating/organisation.md, and "A system library and another Node major" in
# docs/operating/container.md, whose image is then checked.
set -eu
[ "$#" -eq 1 ] || { echo "usage: $0 IMAGE" >&2; exit 2; }
image="$1"
tools="$image-derived"
node="$image-derived-node"
trap 'docker image rm -f "$tools" "$node" >/dev/null 2>&1 || true' EXIT

# The first Dockerfile under the heading line $2 of the guide $1.
documented() {
    found="$(awk -v heading="$2" '/^##+ / { section = ($0 == heading) }
        section && /^```dockerfile$/ { fenced = 1; next }
        fenced && /^```$/ { exit }
        fenced' "$1")"
    printf '%s\n' "$found" | grep -qx 'FROM biffo-fleet' ||
        { echo "no Dockerfile with 'FROM biffo-fleet' under '$2' in $1" >&2; return 1; }
    printf '%s\n' "$found"
}

# --no-cache: a cached layer would hide an `apt-get update` that fails today.
build() {
    printf '%s\n' "$1" | sed "s|^FROM biffo-fleet\$|FROM $image|" | docker build --no-cache -t "$2" -
}

dockerfile="$(documented docs/operating/organisation.md '## Extra tools')"
build "$dockerfile" "$tools"

dockerfile="$(documented docs/operating/container.md '### A system library and another Node major')"
major="$(printf '%s\n' "$dockerfile" | sed -n 's/^FROM node:\([0-9][0-9]*\)\..*/\1/p')"
[ -n "$major" ] || { echo "the recipe names no pinned Node image" >&2; exit 1; }
build "$dockerfile" "$node"

# Runs the program $1 in the Node image, as the image's own user.
inside() {
    program="$1"
    shift
    docker run --rm --network none --entrypoint "$program" "$node" "$@"
}
version="$(inside node --version)"
case "$version" in
    "v$major".*) ;;
    *) echo "node --version is '$version', the guide documents Node $major" >&2; exit 1 ;;
esac
inside npm --version
inside python3 -c 'import ctypes; ctypes.CDLL("libcurl.so.4")'
uid="$(inside id -u)"
[ "$uid" = 10001 ] || { echo "the image runs as uid $uid, not 10001" >&2; exit 1; }
echo "ok   Node $version, libcurl.so.4 loads, uid $uid"
