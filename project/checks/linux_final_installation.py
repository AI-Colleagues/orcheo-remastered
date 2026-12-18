"""Verify retained revisions execute after installing the final package wheel."""

import argparse
import hashlib
import json
import subprocess
import time
from pathlib import Path

import orcheo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--exports", type=Path, required=True)
    parser.add_argument("--public-release", type=Path, required=True)
    args = parser.parse_args()
    state = json.loads((args.workdir / "state.json").read_text())
    release = json.loads(args.public_release.read_text())
    root = Path(orcheo.__file__).resolve()
    assert "site-packages" in root.parts

    def cli(*command):
        process = subprocess.run(
            [str(args.cli), *map(str, command), "--json"],
            capture_output=True,
            text=True,
            timeout=100,
        )
        response = json.loads(process.stdout)
        assert process.returncode == 0, response
        return response["data"]

    subprocess.run(
        ["systemctl", "start", "orcheo-api@gates.service"], check=True, timeout=30
    )
    time.sleep(0.5)
    cli("workspace", "pause")
    evidence = cli("runtime", "check")
    assert evidence["contractTestsPassed"] and not evidence["blocked"]
    cli("workspace", "resume")
    subprocess.run(
        ["systemctl", "start", "orcheo-worker@gates.service"], check=True, timeout=30
    )
    records = []
    try:
        for index, filename in enumerate(("latest.md", "release.md")):
            key = cli("runs", "new-key")["key"]
            result = cli(
                "run",
                f"release-notes@{state['revisions'][index]}",
                "--input",
                state["inputs"],
                "--key",
                key,
                "--allow-write",
                "save",
                "--approval",
                json.dumps(state["approvals"][index]),
                "--wait",
                "--timeout",
                "60",
            )
            assert result["state"] == "succeeded" and result["outputs"] == {
                "tag": release["tag_name"]
            }
            assert (args.exports / filename).read_bytes() == release["body"].encode()
            records.append({**result, "verifiedDestination": filename})
    finally:
        subprocess.run(
            ["systemctl", "stop", "orcheo-worker@gates.service"], check=True, timeout=30
        )
    print(
        json.dumps(
            {
                "installedModule": str(root),
                "compatibility": evidence,
                "runs": records,
                "releaseSha256": hashlib.sha256(release["body"].encode()).hexdigest(),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
