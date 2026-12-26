"""Reject a candidate Filesystem build whose exposed schema fingerprint changes."""

import argparse
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from orcheo.core import Diagnostic
from service_calls import new_key, submit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    args = parser.parse_args()
    assert os.environ["ORCHEO_WORKSPACE"] == "gates"
    state = json.loads((args.workdir / "state.json").read_text())
    profile = Path(os.environ["ORCHEO_PROFILES"])
    approved_profile = profile.read_text()
    approved_root = Path("/opt/orcheo/servers/filesystem")
    candidate_root = approved_root.with_name("filesystem-drift")
    shutil.copytree(approved_root, candidate_root, symlinks=True)
    implementation = (
        candidate_root
        / "node_modules/@modelcontextprotocol/server-filesystem/dist/server.js"
    )
    original = implementation.read_text()
    changed = original.replace(
        "The file to create, or to overwrite",
        "The changed tool schema to create, or to overwrite",
        1,
    )
    assert changed != original
    implementation.write_text(changed)

    def cli(*command, code=0):
        proc = subprocess.run(
            [str(args.cli), *map(str, command), "--json"],
            capture_output=True,
            text=True,
            timeout=100,
        )
        response = json.loads(proc.stdout)
        assert proc.returncode == code, response
        return response

    def service(operation):
        subprocess.run(
            ["systemctl", operation, "orcheo-api@gates.service"], check=True, timeout=25
        )
        if operation == "start":
            time.sleep(0.5)

    cli("workspace", "pause")
    service("stop")
    profile.write_text(
        approved_profile.replace(str(approved_root), str(candidate_root))
    )
    try:
        service("start")
        # Discovery is explicitly authorized curation, and makes no tool call.
        discovered = cli("servers", "discover", "filesystem")["data"]
        fingerprint = next(
            tool["fingerprint"]
            for tool in discovered["tools"]
            if tool["name"] == "write_file"
        )
        assert (
            fingerprint
            != "77f3f31bffac75418b8642b245c14d7a9f16341d920622e8a4c41f2c2c6fdf3f"
        )
        candidate = cli(
            "servers", "approve", "filesystem", "--build", discovered["build"], code=3
        )["data"]
        assert not candidate["approved"] and not candidate["contractTestsPassed"]
        assert set(state["revisions"]) <= set(candidate["blocked"])
        cli("workspace", "resume")
        try:
            submit(
                f"release-notes@{state['revisions'][1]}",
                state["inputs"],
                new_key(),
                approval=state["approvals"][1],
            )
        except Diagnostic as exc:
            assert exc.exit_code == 3, exc.data
            refused = [exc.data]
        else:
            raise AssertionError("A run started against a drifted contract")
        cli("workspace", "pause")
        service("stop")
    finally:
        profile.write_text(approved_profile)
    service("start")
    restored = cli("runtime", "check")["data"]
    assert restored["contractTestsPassed"] and not restored["blocked"]
    cli("workspace", "resume")
    print(
        json.dumps(
            {
                "candidateFingerprint": fingerprint,
                "candidateBuild": discovered["build"],
                "approvalRejected": candidate,
                "submissionRejected": refused,
                "restoredApprovedBuild": restored,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
