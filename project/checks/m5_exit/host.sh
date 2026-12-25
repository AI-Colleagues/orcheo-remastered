#!/bin/sh
# The operator's host steps for the M5 exit run, as deploy/README.md gives
# them, with every API call going through the TLS proxy (ORCHEO_URL).
# Prints one JSON reply per step to $ORCHEO_M5_RUN/host.jsonl.
set -eu
M5=$(cd "$ORCHEO_M5_RUN" && pwd)
cd "$(dirname "$0")/../../.."
set -a
. "$M5/workspace.env"
set +a
out="$M5/host.jsonl"
: > "$out"
step() {
  name=$1
  shift
  printf '{"step": "%s", "reply": ' "$name" >> "$out"
  uv run orcheo "$@" --json | tr -d '\n' >> "$out"
  printf '}\n' >> "$out"
}
# These read the database directly, before the API runs.
step migrate migrate
step init init --actor operator
uv run orcheo servers discover github --synthetic --json > "$M5/discover.json"
echo ready
