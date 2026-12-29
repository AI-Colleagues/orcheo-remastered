#!/usr/bin/env bash
# The supervisor runs as root so it can terminate package-manager descendants.
set -u
if ! sudo -n true >/dev/null 2>&1; then
  echo "Chromium dependency setup failed: sudo unavailable."
  exit 1
fi
# The runner may signal only the shell. Ask sudo to forward TERM to its
# supervisor, then wait for the supervisor's bounded cleanup to complete.
child=
cancel_status=0
interrupted=0
cancel() {
  cancel_status=$1
  interrupted=1
  if [ -n "$child" ]; then
    sudo -n kill -TERM "$child" >/dev/null 2>&1 || :
  fi
}
trap 'cancel 130' INT
trap 'cancel 143' TERM
if [ "$cancel_status" -ne 0 ]; then
  exit "$cancel_status"
fi
sudo -n "$PWD/.venv/bin/python" -I project/checks/browser_deps_supervisor.py 2>/dev/null &
child=$!
if [ "$cancel_status" -ne 0 ]; then
  sudo -n kill -TERM "$child" >/dev/null 2>&1 || :
fi
while :; do
  interrupted=0
  wait "$child"
  status=$?
  if [ "$interrupted" -eq 0 ]; then
    break
  fi
done
if [ "$cancel_status" -ne 0 ]; then
  status=$cancel_status
fi
if [ "$status" -ne 0 ]; then
  echo "Chromium dependency supervisor failed (exit $status). Check the locked Python environment, sudo and Linux subreaper support; see setup categories above."
fi
exit "$status"
