"""Publish and run the OAuth triage test in an isolated Orcheo workspace.

Run from the repository root with the workspace environment loaded. The run
command creates at most one Linear issue. Use a test repository with exactly
one failing PR. Slack is deliberately excluded.
"""

import argparse
import json
from pathlib import Path

from orcheo.cli import local_service
from orcheo.compiler import approval
from orcheo.core import new_id
from orcheo.worker import Worker

RECIPE = "pr-triage-oauth"


def publish(service, token, state_file):
    if state_file.exists():
        raise SystemExit("State file already exists. Use a new file for a new publication.")
    connections = {c["alias"]: c["id"] for c in service.connections(token)}
    source = Path("project/examples/pr_triage_oauth.py").read_text()
    candidate = service.resolve(token, RECIPE, source, "new")
    fixture = json.loads(Path("project/examples/pr-triage-fixtures/mixed.json").read_text())
    fixture["inputs"].pop("channel")
    fixture["steps"].pop("notify")
    fixture["expectCalls"].remove("notify")
    rows = fixture["expectOutputs"]
    fixture["expectOutputs"] = {
        "rows": rows,
        "digest": "\n".join(f"#{r['number']} — {r['status']}" for r in rows),
    }
    names = {
        "github.list_pull_requests": "github_oauth.triage_list_pull_requests",
        "github.get_checks": "github_oauth.triage_get_checks",
        "github.get_reviews": "github_oauth.triage_get_reviews",
    }
    for step in fixture["steps"].values():
        target = step["expectTarget"]
        target["tool"] = names.get(target["tool"], target["tool"])
        target.pop("version", None)
        target["connectionId"] = connections[target["connection"]]
    result = service.publish(
        token, RECIPE, source, "new", candidate["lock"], candidate["planDigest"],
        {"mixed.json": fixture}, candidate["planDigest"],
    )
    state_file.write_text(json.dumps({k: result[k] for k in ("revision", "planDigest")}))
    print("Published", result["revision"])


def run(service, token, state_file):
    state = json.loads(state_file.read_text())
    # Persist the idempotency key before submitting so a retry cannot create
    # a second run if the process stops after submission.
    if "key" not in state:
        state["key"] = service.epoch(token)["epoch"] + ":" + new_id()
        state_file.write_text(json.dumps(state))
    reviewed = approval(service.workspace, RECIPE, state["revision"], state["planDigest"])
    result = service.submit(
        token, RECIPE, state["revision"],
        {"owner": "AI-Colleagues", "repo": "orcheo-test", "team": "ORCH"},
        [{"path": ["rows", "ticket"], "limit": 1}], reviewed, state["key"],
    )
    state["run"] = result["id"]
    state_file.write_text(json.dumps(state))
    worker = Worker(service, synthetic=True)
    with worker.ownership():
        worker.run_once()
    status(service, token, state_file)


def status(service, token, state_file):
    state = json.loads(state_file.read_text())
    result = service.get_run(token, state["run"])
    print(json.dumps({k: result.get(k) for k in ("id", "state", "outputs", "diagnostics")},
                     ensure_ascii=False))


if __name__ == "__main__":
    import os

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("publish", "run", "status"))
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--execute", action="store_true", help="Allow the live Linear write")
    args = parser.parse_args()
    if args.action == "run" and not args.execute:
        parser.error("run requires --execute")
    service = local_service()
    {"publish": publish, "run": run, "status": status}[args.action](
        service, os.environ["ORCHEO_TOKEN"], args.state_file
    )
