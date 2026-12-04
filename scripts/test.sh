#!/bin/sh
# Hermetic test run: fake HOME/credentials/state paths, gh and git push shimmed to fail.
cd "$(dirname "$0")/.." && exec python3 -m consumer._testing "$@"
