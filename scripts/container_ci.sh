#!/bin/sh
# Runs inside the built image (CI job `container`), as the image's own user, with no network:
#   docker run --rm --network none -v "$PWD:/src:ro" --entrypoint sh IMAGE /src/scripts/container_ci.sh
# Checks the image itself (scripts/container_check.py), then runs the hermetic quickstart test against
# a copy of the image's code, with only the documentation it reads (docs/ and README.md) taken from the
# mounted source.
set -eu
SRC="${SRC:-/src}"
python3 "$SRC/scripts/container_check.py" "$SRC/Dockerfile"
biffo-fleet --help >/dev/null
WORK="$(mktemp -d)"
cp -r /opt/biffo-fleet "$WORK/tree"
cp -r "$SRC/docs" "$WORK/tree/docs"
cp "$SRC/README.md" "$WORK/tree/README.md"
cd "$WORK/tree"
python3 -m consumer._testing consumer.test_quickstart
