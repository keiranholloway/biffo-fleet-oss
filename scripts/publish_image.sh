#!/bin/sh
# Build the container image for a release tag, check it runs and push it (release.yml, job `image`):
#   scripts/publish_image.sh ghcr.io/OWNER/REPO vX.Y.Z[-prerelease]
# The image is tagged with the version, and with `latest` unless the version is a pre-release.
# Run it from the source root, already logged in to the registry.
set -eu
[ "$#" -eq 2 ] || { echo "usage: $0 IMAGE vX.Y.Z[-prerelease]" >&2; exit 2; }
image="$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" # registries accept lower-case names only
version="${2#v}"
# The source label links the GHCR package to its repository.
docker build \
    --label "org.opencontainers.image.source=${GITHUB_SERVER_URL:-https://github.com}/${GITHUB_REPOSITORY:-}" \
    --label "org.opencontainers.image.version=$version" \
    -t "$image:$version" .
docker run --rm --network none "$image:$version" --help >/dev/null
docker push "$image:$version"
case "$version" in
    *-*) echo "$version is a pre-release: latest is not moved" ;;
    *)
        docker tag "$image:$version" "$image:latest"
        docker push "$image:latest"
        ;;
esac
