"""Exercise the installed private service with reviewed upstream MCP profiles.

Run in the disposable Linux acceptance installation as an operator able to
start/stop the worker. The public-release gateway uses a synthetic scoped
credential; this does not need a user's GitHub credential.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--cli", type=Path, required=True)
    parser.add_argument("--public-release", type=Path, required=True)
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
    for package, alias, qualified, policy, fingerprint in [
        (
            "github",
            "source",
            "github.get_latest_release",
            {
                "repositories": [
                    "github/github-mcp-server",
                    "github/orcheo-empty-notes-probe",
                ]
            },
            "b68e75cc8ec9ab1ddb3878fc67fb9e6e6aed11050861d6e2c20673e9764447cd",
        ),
        (
            "filesystem",
            "docs",
            "filesystem.write_file",
            {"extensions": [".md"]},
            "77f3f31bffac75418b8642b245c14d7a9f16341d920622e8a4c41f2c2c6fdf3f",
        ),
    ]:
        connection = {
            "id": cli("connections", "new-id")["id"],
            "alias": alias,
            "package": package,
            "profile": package,
            "build": cli("build-digest", package)["build"],
            "allowedTools": [qualified],
            "contracts": {qualified: fingerprint},
            "policy": policy,
            "enabled": True,
        }
        if package == "github":
            connection["credentialRef"] = "ORCHEO_GITHUB_TOKEN"
        bindings.append(connection)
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
    candidate = cli("recipes", "resolve", recipe, "--base", "new", "--lock-out", lock)
    ids = {binding["alias"]: binding["id"] for binding in bindings}
    for path in fixtures.glob("*.json"):
        fixture = json.loads(path.read_text())
        for step in fixture["steps"].values():
            target = step["expectTarget"]
            target["connectionId"] = ids[target["connection"]]
        path.write_text(json.dumps(fixture))
    cli("test", recipe, "--lock", lock, "--fixture", fixtures)
    published = cli(
        "publish",
        recipe,
        "--base",
        "new",
        "--lock",
        lock,
        "--accept-pin-changes",
        candidate["planDigest"],
        "--fixture",
        fixtures,
    )
    first_id = published["revision"]
    first = cli("preview", recipe)["approval"]
    inputs = args.workdir / "inputs.json"
    inputs.write_text(json.dumps({"owner": "github", "repo": "github-mcp-server"}))
    empty = args.workdir / "empty.json"
    empty.write_text(
        json.dumps({"owner": "github", "repo": "orcheo-empty-notes-probe"})
    )

    def submit(
        revision, approval, *, input_file=inputs, wait=True, code=0, approved=True
    ):
        key = cli("runs", "new-key")["key"]
        command = [
            "run",
            f"release-notes@{revision}",
            "--input",
            input_file,
            "--key",
            key,
            "--allow-write",
            "save",
        ]
        if approved:
            command += ["--approval", json.dumps(approval)]
        if wait:
            command += ["--wait", "--timeout", "45"]
        return cli(*command, code=code)

    submit(first_id, first, code=3, approved=False)
    systemctl("start")
    first_run = submit(first_id, first)
    assert first_run["state"] == "succeeded" and first_run["outputs"] == {"tag": tag}
    assert (args.exports / "latest.md").read_bytes() == body
    no_notes = submit(first_id, first, input_file=empty, code=4)
    assert no_notes["state"] == "failed"
    no_notes_steps = cli("runs", "get", no_notes["id"])["steps"]
    assert all(
        step["state"] != "succeeded"
        for step in no_notes_steps
        if step["step"] == "save"
    )
    assert (args.exports / "latest.md").read_bytes() == body

    recipe.write_text(
        recipe.read_text().replace("/exports/latest.md", "/exports/release.md")
    )
    success = fixtures / "success.json"
    fixture = json.loads(success.read_text())
    fixture["steps"]["save"]["expectArgs"]["path"] = "/exports/release.md"
    success.write_text(json.dumps(fixture))
    cli("test", recipe, "--fixture", fixtures)
    second = cli("publish", recipe, "--base", first_id, "--fixture", fixtures)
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
        denied = cli("runs", "get", queued["id"])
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
            "initial": cli("runs", "get", first_run["id"]),
            "noNotes": cli("runs", "get", no_notes["id"]),
            "edited": cli("runs", "get", second_run["id"]),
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
