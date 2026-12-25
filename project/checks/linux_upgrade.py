"""Exercise compatible and regressing runtime/build candidates on the disposable VM."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    args = parser.parse_args()
    state = json.loads((args.workdir / "state.json").read_text())
    first, second = state["revisions"]
    approval1, approval2 = state["approvals"]
    api = "orcheo-api@gates.service"
    worker = "orcheo-worker@gates.service"
    assert os.environ["ORCHEO_WORKSPACE"] == "gates"
    import orcheo

    source = Path(orcheo.__file__).resolve().parent
    assert Path("/opt/orcheo") in source.parents
    runtime_file, mcp_file = source / "runtime.py", source / "mcp.py"
    original_runtime, original_mcp = runtime_file.read_text(), mcp_file.read_text()
    profile_file = Path(os.environ["ORCHEO_PROFILES"])
    initial_profile = profile_file.read_text()
    config_path = Path(state["config"])
    config = json.loads(config_path.read_text())

    def cli(*command, code=0):
        proc = subprocess.run(
            [str(args.cli), *map(str, command), "--json"],
            capture_output=True,
            text=True,
            timeout=100,
        )
        result = json.loads(proc.stdout)
        if proc.returncode != code:
            raise RuntimeError(
                f"CLI {command[:2]}: {result.get('diagnostics')}, {result.get('data')}"
            )
        return result

    def sysctl(operation, unit):
        subprocess.run(["systemctl", operation, unit], check=True, timeout=30)
        if unit == api and operation in ("start", "restart"):
            for _ in range(50):
                try:
                    cli("connections", "list")
                    break
                except (RuntimeError, ValueError):
                    time.sleep(0.1)
            else:
                raise RuntimeError("API did not start")

    def pause():
        sysctl("stop", worker)
        cli("workspace", "pause")

    def resume():
        cli("workspace", "resume")

    def run(revision, approval, *, wait=True, code=0):
        key = cli("runs", "new-key")["data"]["key"]
        command = [
            "run",
            f"release-notes@{revision}",
            "--input",
            state["inputs"],
            "--key",
            key,
            "--allow-write",
            "save",
            "--approval",
            json.dumps(approval),
        ]
        if wait:
            command += ["--wait", "--timeout", "45"]
        return cli(*command, code=code)

    def update_enabled(enabled):
        # The operator's reviewed configuration must include the same build
        # as the active profile before applying a connection change.
        for binding in config["connections"]:
            if binding["package"] == "filesystem":
                binding["enabled"] = enabled
        config_path.write_text(json.dumps(config))
        impact = cli("connections", "apply", config_path, "--dry-run")["data"]
        arguments = ["connections", "apply", config_path]
        if impact["blocked"]:
            arguments += ["--accept-impact", impact["impactDigest"]]
        cli(*arguments)

    def expire_evidence(revision):
        payload = """from orcheo.cli import local_service
from pathlib import Path
import sys
service=local_service()
with service.storage.transaction(write=True) as (conn,state,verified):
    record=service.revision(conn,"release-notes",sys.argv[1])
    key=service.evidence_key(record,service.build_map(conn,record,allow_disabled=True))
    conn.execute("DELETE FROM evidence WHERE workspace_id=%s AND kind='fixture' AND id=%s",(service.workspace,key))
"""
        command = [
            "runuser",
            "-u",
            "orcheo",
            "--",
            str(args.cli.parent / "python"),
            "-c",
            payload,
            revision,
        ]
        subprocess.run(command, env=os.environ.copy(), check=True, timeout=20)

    report = {}
    pause()
    sysctl("stop", api)
    # Node is part of the reviewed Filesystem build artifact tree.
    patched_profile = initial_profile.replace(
        "/opt/orcheo/servers/node", "/opt/orcheo/servers/node-candidate"
    )
    profile_file.write_text(patched_profile)
    sysctl("start", api)
    patch_build = cli("build-digest", "filesystem")["data"]["build"]
    approved = cli("servers", "approve", "filesystem", "--build", patch_build)["data"]
    assert approved["approved"] and approved["contractTestsPassed"]
    assert set(approved["checkedRevisions"]) >= {first, second}
    report["compatibleBuild"] = approved
    report["patchedBuild"] = patch_build
    for binding in config["connections"]:
        if binding["package"] == "filesystem":
            binding["build"] = patch_build
    config_path.write_text(json.dumps(config))
    resume()
    sysctl("start", worker)
    assert run(first, approval1)["data"]["state"] == "succeeded"
    assert run(second, approval2)["data"]["state"] == "succeeded"
    sysctl("stop", worker)
    expire_evidence(second)
    rejected = run(second, approval2, code=3)
    assert rejected["diagnostics"][0]["code"] == "FIXTURE_EVIDENCE_REQUIRED"
    report["missingPatchedBuildFixtureEvidence"] = rejected["diagnostics"]

    pause()
    rechecked = cli("runtime", "check")["data"]
    assert rechecked["contractTestsPassed"]
    resume()
    sysctl("start", worker)
    assert run(second, approval2)["data"]["state"] == "succeeded"
    sysctl("stop", worker)

    # Queue under the working runtime, then activate a candidate whose
    # normalized fixture path regresses for only the edited revision.
    queued = run(second, approval2, wait=False)["data"]
    pause()
    update_enabled(False)
    sysctl("stop", api)
    needle = "    if plan["
    # Inject only into the graph runtime function, not the raw MCP runner.
    start = original_runtime.index("async def execute(")
    location = original_runtime.index(needle, start)
    regression = """    if plan.get("steps", {}).get("save", {}).get("args", {}).get("path") == "/exports/release.md":
        raise Diagnostic("CANDIDATE_FIXTURE_REGRESSION")
"""
    runtime_file.write_text(
        original_runtime[:location] + regression + original_runtime[location:]
    )
    try:
        sysctl("start", api)
        candidate = cli("runtime", "check", code=3)["data"]
        assert (
            candidate["contractTestsPassed"]
            and second in candidate["blocked"]
            and first not in candidate["blocked"]
        )
        report["fixtureRegressionCandidate"] = candidate
        update_enabled(True)
        resume()
        sysctl("start", worker)
        for _ in range(80):
            failed = cli("runs", "get", queued["id"])["data"]
            if failed["state"] not in ("running", "queued"):
                break
            time.sleep(0.1)
        assert failed["state"] == "failed"
        assert not any(step["state"] == "succeeded" for step in failed["steps"])
        assert run(first, approval1)["data"]["state"] == "succeeded"
        blocked = run(second, approval2, code=3)
        report["queuedBeforeUpgrade"] = failed
        report["rejectedRegressedRevision"] = blocked["diagnostics"]
        pause()
        sysctl("stop", api)
    finally:
        runtime_file.write_text(original_runtime)

    # Regress raw decoding only. Stored normalized fixtures continue to pass,
    # while the upstream raw contract tests must block both revisions.
    mcp_file.write_text(
        original_mcp.replace(
            '"tag_name": value["tag_name"]', '"tag_name": "regressed-tag"', 1
        )
    )
    try:
        sysctl("start", api)
        decoder = cli("runtime", "check", code=3)["data"]
        assert not decoder["contractTestsPassed"] and {first, second} <= set(
            decoder["blocked"]
        )
        report["rawDecoderRegression"] = decoder
        sysctl("stop", api)
    finally:
        mcp_file.write_text(original_mcp)
    sysctl("start", api)
    final = cli("runtime", "check")["data"]
    assert final["contractTestsPassed"] and not final["blocked"]
    report["restoredRuntime"] = final
    resume()
    sysctl("start", worker)
    report["successfulAfterRecovery"] = run(second, approval2)["data"]
    sysctl("stop", worker)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
