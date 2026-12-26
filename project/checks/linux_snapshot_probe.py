"""Verify an actual VM snapshot with a missing or independently advanced state volume."""

import json
import os
import subprocess
from pathlib import Path

from orcheo.core import Diagnostic
from service_calls import get_run, new_key


def main():
    cli = "/opt/orcheo/.venv/bin/orcheo"
    state_path = Path("/srv/orcheo/live-gate/snapshot-run.json")
    run = json.loads(state_path.read_text())["id"]

    def call(*args, expected):
        process = subprocess.run(
            [cli, *args, "--json"], capture_output=True, text=True, timeout=30
        )
        value = json.loads(process.stdout)
        assert process.returncode == expected, value
        return value

    try:
        new_key()
    except Diagnostic as exc:
        epoch = exc
    else:
        raise AssertionError("A request key was issued for unverified history")
    assert epoch.data["code"] == "HISTORY_UNVERIFIED" and epoch.exit_code == 3
    resume = call("workspace", "resume", expected=3)
    assert resume["diagnostics"][0]["code"] == "HISTORY_UNVERIFIED"
    result = get_run(run)
    assert (
        result["state"] == "queued"
        and result["recoveryStatus"] == "unverified_snapshot"
    )
    worker = subprocess.run(
        [
            "systemd-run",
            "--quiet",
            "--wait",
            "--pipe",
            "--collect",
            "--unit=orcheo-snapshot-worker",
            "--uid=orcheo",
            "--property=EnvironmentFile=/etc/orcheo/gates.env",
            cli,
            "worker",
            "--once",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    blocked = json.loads(worker.stdout)
    assert (
        worker.returncode == 3
        and blocked["diagnostics"][0]["code"] == "HISTORY_UNVERIFIED"
    )
    external = Path(os.environ["ORCHEO_STATE_DIR"]) / (
        os.environ["ORCHEO_WORKSPACE"] + ".json"
    )
    assert json.loads(external.read_text())["paused"]
    print(
        json.dumps(
            {
                "snapshotRun": result,
                "newKey": [epoch.data],
                "resume": resume["diagnostics"],
                "worker": blocked["diagnostics"],
                "externalPaused": True,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
