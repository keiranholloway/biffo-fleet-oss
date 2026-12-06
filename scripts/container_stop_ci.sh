#!/bin/sh
# `docker stop` the image's foreground poller (against a fake GitHub) and require a clean exit:
#   scripts/container_stop_ci.sh IMAGE
# Run from the repository root (CI job `container`).
set -eu
image="$1"
name="biffo-fleet-stop-$$"
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT
docker run -d --name "$name" --network none --cap-drop ALL --security-opt no-new-privileges \
  -v "$PWD:/src:ro" --entrypoint /usr/bin/tini "$image" -- python3 /src/scripts/container_fake_poller.py >/dev/null
tries=0
until docker logs "$name" 2>&1 | grep -q "fake-poller: reading"; do
  tries=$((tries + 1))
  if [ "$tries" -ge 60 ]; then docker logs "$name"; echo "the poller did not start" >&2; exit 1; fi
  sleep 1
done
docker stop -t 60 "$name" >/dev/null
docker logs "$name"
code="$(docker inspect -f '{{.State.ExitCode}}' "$name")"
if [ "$code" != 0 ]; then echo "the poller exited $code on SIGTERM" >&2; exit 1; fi
docker logs "$name" 2>&1 | grep -q "signal 15 received"
docker logs "$name" 2>&1 | grep -q "in-flight work finished"
echo "ok   the poller stopped cleanly on SIGTERM"
