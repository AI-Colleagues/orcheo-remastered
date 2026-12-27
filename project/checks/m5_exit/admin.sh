#!/bin/sh
# The operator's administration once the API is up behind the proxy: apply
# the GitHub connection, grant the agent, check the runtime and run doctor.
set -eu
M5=$(cd "$ORCHEO_M5_RUN" && pwd)
cd "$(dirname "$0")/../../.."
set -a
. "$M5/workspace.env"
set +a
out="$M5/host.jsonl"
step() {
  name=$1
  shift
  printf '{"step": "%s", "reply": ' "$name" >> "$out"
  uv run orcheo "$@" --json | tr -d '\n' >> "$out"
  printf '}\n' >> "$out"
}
uv run orcheo packages apply tests/data/sample.json --recommend --json > "$M5/sample-package.json"
id=$(uv run orcheo connections new-id --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["data"]["id"])')
python3 - "$M5" "$id" <<'EOF'
import json, sys
run, cid = sys.argv[1], sys.argv[2]
d = json.load(open(f"{run}/discover.json"))["data"]
config = {"connections": [{
    "id": cid, "alias": "source", "package": "sample", "profile": "sample",
    "build": d["build"], "enabled": True,
    "allowedTools": ["sample.get_latest_release"],
    "contracts": {"sample.get_latest_release": d["tools"][0]["fingerprint"]},
    "policy": {"repositories": ["acme/widget"]},
}]}
json.dump(config, open(f"{run}/connections.json", "w"), indent=2)
EOF
step "connections apply (dry run)" connections apply "$M5/connections.json" --dry-run
step "connections apply" connections apply "$M5/connections.json"
step "grant agent" grants apply agent --permission read --permission publish --permission execute --token-env AGENT_TOKEN
step "workspace pause" workspace pause
step "runtime check" runtime check
step "workspace resume" workspace resume
set +e
step doctor doctor
set -e
echo ready
