"""Exercise the installed private service with a hosted GitHub connection and a reviewed Filesystem profile.

Run in the disposable Linux acceptance installation as an operator able to
start/stop the worker. Configure the hosted GitHub OAuth connection as source before running.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

from orcheo.core import Diagnostic
from service_calls import get_run, new_key, publish, resolve
from service_calls import submit as submit_run

ROOT = Path(__file__).resolve().parents[2]


def repository(value):
    parts = value.split("/")
    if len(parts) != 2 or not all(parts) or any(c.isspace() for c in value):
        raise argparse.ArgumentTypeError("expected OWNER/REPO")
    return {"owner": parts[0], "repo": parts[1]}


def check_no_notes(run):
    """Require a successful read and a withheld write for a missing body."""
    assert run["state"] == "failed", run["state"]
    steps = {step["step"]: step for step in run["steps"]}
    assert steps["fetch"]["state"] == "succeeded" and steps["fetch"]["sent"] is True
    assert steps["save"]["state"] == "failed" and steps["save"]["sent"] is False
    assert steps["save"].get("diagnostic", {}).get("code") in {
        "INVALID_ARGUMENT_VALUE", "MISSING_STATE_VALUE"
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--cli", type=Path, required=True)
    parser.add_argument("--public-release", type=Path, required=True)
    parser.add_argument(
        "--no-notes-repository", type=repository, required=True, metavar="OWNER/REPO",
        help="Accessible GitHub repository whose latest release has no body",
    )
    parser.add_argument("--exports", type=Path, required=True)
    parser.add_argument("--worker", default="orcheo-worker@gates.service")
    args = parser.parse_args()
    args.workdir.mkdir(parents=True, exist_ok=False)
    release = json.loads(args.public_release.read_text())
    tag = release["tag_name"]
    body = release["body"].encode()
    calls = []

    def cli(*command, code=0):
        result = subprocess.run(
            [str(args.cli), *map(str, command), "--json"],
            text=True,
            capture_output=True,
            timeout=100,
        )
        response = json.loads(result.stdout)
        if result.returncode != code:
            raise RuntimeError(
                f"CLI {command[:2]}: {response.get('diagnostics')}, exit {result.returncode}"
            )
        calls.append(
            {
                "command": list(map(str, command[:2])),
                "exit": result.returncode,
                "diagnostics": response.get("diagnostics", []),
            }
        )
        return response.get("data")

    def systemctl(operation):
        subprocess.run(["systemctl", operation, args.worker], check=True, timeout=25)

    bindings = []
    connections = cli("connections", "list")
    source = next((c for c in connections if c["alias"] == "source"), None)
    if not source or source.get("kind") != "remote" or source["package"] != "github_oauth":
        raise RuntimeError("Configure the hosted github_oauth source connection first")
    qualified = "filesystem.write_file"
    bindings.append({
        "id": cli("connections", "new-id")["id"],
        "alias": "docs",
        "package": "filesystem",
        "profile": "filesystem",
        "build": cli("build-digest", "filesystem")["build"],
        "allowedTools": [qualified],
        "contracts": {qualified: "77f3f31bffac75418b8642b245c14d7a9f16341d920622e8a4c41f2c2c6fdf3f"},
        "policy": {"extensions": [".md"]},
        "enabled": True,
    })
    config = args.workdir / "connections.json"
    config.write_text(json.dumps({"connections": bindings}))
    cli("connections", "apply", config, "--dry-run")
    cli("connections", "apply", config)
    cli("workspace", "pause")
    evidence = cli("runtime", "check")
    assert evidence["contractTestsPassed"]
    cli("workspace", "resume")
    recipe = args.workdir / "release.py"
    shutil.copyfile(ROOT / "project/examples/release.py", recipe)
    fixtures = args.workdir / "fixtures"
    shutil.copytree(ROOT / "project/examples/fixtures", fixtures)
    lock = args.workdir / "candidate.lock.json"
    candidate = resolve("release-notes", recipe, "new", lock)
    ids = {binding["alias"]: binding["id"] for binding in [source, *bindings]}
    for path in fixtures.glob("*.json"):
        fixture = json.loads(path.read_text())
        for step in fixture["steps"].values():
            target = step["expectTarget"]
            target["connectionId"] = ids[target["connection"]]
        path.write_text(json.dumps(fixture))
    cli("test", recipe, "--lock", lock, "--fixture", fixtures)
    published = publish(
        recipe, "new", fixtures, lock_file=lock, accepted=candidate["planDigest"]
    )
    first_id = published["revision"]
    first = cli("preview", recipe)["approval"]
    inputs = args.workdir / "inputs.json"
    inputs.write_text(json.dumps({"owner": "github", "repo": "github-mcp-server"}))
    empty = args.workdir / "empty.json"
    empty.write_text(json.dumps(args.no_notes_repository))

    def submit(revision, approval, *, input_file=inputs, wait=True):
        return submit_run(
            f"release-notes@{revision}",
            input_file,
            new_key(),
            approval=approval,
            wait=45 if wait else None,
        )

    try:
        submit(first_id, None)
    except Diagnostic as exc:
        assert exc.exit_code == 3, exc.data
    else:
        raise AssertionError("A write ran without approval")
    systemctl("start")
    first_run = submit(first_id, first)
    assert first_run["state"] == "succeeded" and first_run["outputs"] == {"tag": tag}
    assert (args.exports / "latest.md").read_bytes() == body
    no_notes = submit(first_id, first, input_file=empty)
    assert no_notes["state"] == "failed"
    check_no_notes(get_run(no_notes["id"]))
    assert (args.exports / "latest.md").read_bytes() == body

    recipe.write_text(
        recipe.read_text().replace("/exports/latest.md", "/exports/release.md")
    )
    success = fixtures / "success.json"
    fixture = json.loads(success.read_text())
    fixture["steps"]["save"]["expectArgs"]["path"] = "/exports/release.md"
    success.write_text(json.dumps(fixture))
    cli("test", recipe, "--fixture", fixtures)
    second = publish(recipe, first_id, fixtures)
    second_id = second["revision"]
    second_approval = cli("preview", recipe)["approval"]
    second_run = submit(second_id, second_approval)
    assert second_run["state"] == "succeeded" and second_run["outputs"] == {"tag": tag}
    assert (args.exports / "release.md").read_bytes() == body
    assert (args.exports / "latest.md").read_bytes() == body

    systemctl("stop")
    queued = submit(second_id, second_approval, wait=False)
    cli(
        "grants",
        "apply",
        "operator",
        "--permission",
        "read",
        "--permission",
        "publish",
        "--permission",
        "administer",
    )
    systemctl("start")
    import time

    for _ in range(50):
        denied = get_run(queued["id"])
        if denied["state"] not in ("queued", "running"):
            break
        time.sleep(0.1)
    assert denied["state"] == "failed"
    cli(
        "grants",
        "apply",
        "operator",
        "--permission",
        "read",
        "--permission",
        "publish",
        "--permission",
        "administer",
        "--permission",
        "execute",
    )
    systemctl("stop")
    state = {
        "revisions": [first_id, second_id],
        "approvals": [first, second_approval],
        "inputs": str(inputs),
        "empty": str(empty),
        "config": str(config),
    }
    (args.workdir / "state.json").write_text(json.dumps(state))
    report = {
        "workspace": os.environ["ORCHEO_WORKSPACE"],
        "tag": tag,
        "bodyBytes": len(body),
        "bodySha256": hashlib.sha256(body).hexdigest(),
        "revisions": [first_id, second_id],
        "runs": {
            "initial": get_run(first_run["id"]),
            "noNotes": get_run(no_notes["id"]),
            "edited": get_run(second_run["id"]),
            "revoked": denied,
        },
        "unapprovedWriteDenied": True,
        "bothRevisionDestinationsMatch": True,
        "compatibility": evidence,
        "commands": calls,
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
