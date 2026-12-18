"""Actual upstream file overwrite followed by lost reply and worker recovery."""

import argparse
import hashlib
import json
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cli", type=Path, required=True)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--exports", type=Path, required=True)
    args = parser.parse_args()
    state = json.loads((args.workdir / "state.json").read_text())
    approval = state["approvals"][0]
    revision = state["revisions"][0]
    unit = "orcheo-lost-reply-worker.service"

    def cli(*command):
        process = subprocess.run(
            [str(args.cli), *map(str, command), "--json"],
            capture_output=True,
            text=True,
            timeout=50,
        )
        response = json.loads(process.stdout)
        assert process.returncode == 0, response
        return response["data"]

    key = cli("runs", "new-key")["key"]
    submission = [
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
    run = cli(*submission)
    assert run["state"] == "queued"
    export = args.exports / "latest.md"
    initial_mtime = export.stat().st_mtime_ns
    expected = hashlib.sha256(export.read_bytes()).hexdigest()
    marker = Path("/srv/orcheo/lost-reply-sent")
    marker.unlink(missing_ok=True)
    subprocess.run(
        [
            "systemd-run",
            "--quiet",
            "--unit=" + unit,
            "--uid=orcheo",
            "--property=EnvironmentFile=/etc/orcheo/gates.env",
            "--property=KillMode=mixed",
            "--property=TimeoutStopSec=5",
            "--property=NoNewPrivileges=yes",
            str(args.cli.parent / "python"),
            str(ROOT / "project/checks/worker_lost_reply.py"),
            "--marker",
            str(marker),
        ],
        check=True,
    )
    deadline = time.monotonic() + 25
    while not marker.exists() or export.stat().st_mtime_ns == initial_mtime:
        assert time.monotonic() < deadline, "actual Filesystem overwrite did not occur"
        time.sleep(0.05)
    assert hashlib.sha256(export.read_bytes()).hexdigest() == expected
    written = export.stat().st_mtime_ns
    subprocess.run(
        ["systemctl", "kill", "--signal=SIGKILL", "--kill-whom=main", unit], check=True
    )
    subprocess.run(["systemctl", "stop", unit], check=False, timeout=20)
    subprocess.run(
        [
            "systemd-run",
            "--quiet",
            "--wait",
            "--pipe",
            "--collect",
            "--unit=orcheo-lost-reply-recovery",
            "--uid=orcheo",
            "--property=EnvironmentFile=/etc/orcheo/gates.env",
            str(args.cli),
            "worker",
            "--once",
            "--json",
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    recovered = cli("runs", "get", run["id"])
    retry = cli(*submission)
    assert recovered["state"] == "unknown" and retry["id"] == run["id"]
    assert export.stat().st_mtime_ns == written
    print(
        json.dumps(
            {
                "actualUpstreamWriteObserved": True,
                "replyUnreadBeforeWorkerTermination": True,
                "bodySha256": expected,
                "recovered": recovered,
                "sameRunOnRetry": True,
                "noSecondOverwrite": True,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
