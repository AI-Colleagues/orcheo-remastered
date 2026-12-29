#!/usr/bin/env bash
# GitHub's Ubuntu runners provide sudo and GNU timeout. Run timeout as root
# so it can also stop the package manager and its children on expiry.
set -u

for attempt in 1 2; do
  echo "Chromium system dependencies: attempt ${attempt}/2 (240s limit)"
  if sudo -n timeout --signal=TERM --kill-after=15s 240s \
      "$PWD/.venv/bin/python" -I -m playwright install-deps chromium >/dev/null 2>&1; then
    echo "Chromium system dependencies installed."
    exit 0
  else
    status=$?
  fi
  if [ "$status" -eq 124 ]; then
    echo "Chromium dependency installation timed out."
  else
    echo "Chromium dependency installation failed (exit ${status})."
  fi
  if [ "$attempt" -eq 1 ]; then
    sleep 5
  fi
done
echo "Chromium dependency setup failed after two attempts; inspect runner availability and retry the failed job."
exit 1
