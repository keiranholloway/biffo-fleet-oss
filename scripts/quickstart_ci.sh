#!/bin/sh
# Follow the quickstart's non-interactive steps in a fresh container, against fakes (CI job
# `quickstart`). Installs the package, runs the installed `biffo-fleet` for the commands that
# need no network, then drives `setup` and the manual route (init -> doctor -> onboard -> service
# install) through the real CLI with the external probes replaced (consumer/test_quickstart.py).
# Run it via:
#   docker run --rm -v "$PWD:/src:ro" python:3.13-slim sh /src/scripts/quickstart_ci.sh
set -eu
SRC="${SRC:-/src}"
WORK="$(mktemp -d)"
cp -r "$SRC" "$WORK/repo"
cd "$WORK/repo"
python3 -m venv "$WORK/venv"
"$WORK/venv/bin/pip" install --quiet .
export PATH="$WORK/venv/bin:$PATH"
export HOME="$WORK/home"; mkdir -p "$HOME"
biffo-fleet --help >/dev/null
for c in setup init doctor onboard "service install"; do biffo-fleet $c --help >/dev/null; done
python3 -m consumer._testing consumer.test_quickstart
