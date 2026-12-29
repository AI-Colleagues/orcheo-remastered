#!/usr/bin/env bash
# The supervisor runs as root so it can terminate package-manager descendants.
set -u
if ! sudo -n true >/dev/null 2>&1; then
  echo "Chromium dependency setup failed: sudo unavailable."
  exit 1
fi
sudo -n "$PWD/.venv/bin/python" -I project/checks/browser_deps_supervisor.py 2>/dev/null
