#!/usr/bin/env bash
# Install Playwright browsers once on the workstation, then report availability.
#   bin/install_playwright.sh          install chromium, firefox, webkit, then check
#   bin/install_playwright.sh --check  only report (exit 0 if any browser is installed)
# Browsers land in $PLAYWRIGHT_BROWSERS_PATH or ~/.cache/ms-playwright. Requires npx or python -m playwright.
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "${1:-}" != "--check" ]; then
  if command -v npx >/dev/null 2>&1; then
    npx --yes playwright install chromium firefox webkit
  else
    python3 -m playwright install chromium firefox webkit
  fi
fi

python3 - <<'PY'
import sys
from consumer.environment_brief import browsers_path, installed_browsers
found = installed_browsers()
print(f"Playwright browsers path: {browsers_path()}")
print("Installed: " + (", ".join(found) if found else "none"))
sys.exit(0 if found else 1)
PY
