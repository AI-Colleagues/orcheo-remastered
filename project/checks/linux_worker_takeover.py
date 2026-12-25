"""Run production-group takeover and cleanup failure acceptance in the VM."""

import argparse
import json
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, required=True)
    parser.add_argument("--cli", type=Path, required=True)
    parser.add_argument("--exports", type=Path, required=True)
    args = parser.parse_args()
    state = json.loads((args.workdir / "state.json").read_text())
    revision = state["revisions"][1]
    approved = state["approvals"][1]
    fault_unit = "orcheo-fault-worker.service"
    replacement_unit = "orcheo-replacement-probe.service"

    def cli(*command, code=0):
        proc = subprocess.run(
            [str(args.cli), *map(str, command), "--json"],
            text=True,
            capture_output=True,
            timeout=60,
        )
        result = json.loads(proc.stdout)
        if proc.returncode != code:
            raise RuntimeError(f"CLI {command[:2]}: {result.get('diagnostics')}")
        return result["data"]

    def queue():
        key = cli("runs", "new-key")["key"]
        return cli(
            "run",
            f"release-notes@{revision}",
            "--input",
            state["inputs"],
            "--key",
            key,
            "--allow-write",
            "save",
            "--approval",
            json.dumps(approved),
        )

    def control(*command, check=True):
        return subprocess.run(
            command, capture_output=True, text=True, check=check, timeout=35
        )

    def start_probe(unit, executable, *arguments, wait=False, kill_mode="mixed"):
        cmd = [
            "systemd-run",
            "--quiet",
            "--unit=" + unit,
            "--uid=orcheo",
            "--property=EnvironmentFile=/etc/orcheo/gates.env",
            "--property=NoNewPrivileges=yes",
            "--property=KillMode=" + kill_mode,
            "--property=TimeoutStopSec=5",
            "--working-directory=/opt/orcheo",
        ]
        if wait:
            cmd += ["--wait", "--pipe", "--collect"]
        return control(*cmd, str(executable), *map(str, arguments), check=not wait)

    def replacement(expected=None):
        proc = start_probe(
            replacement_unit, args.cli, "worker", "--once", "--json", wait=True
        )
        result = json.loads(proc.stdout)
        if expected:
            assert (
                proc.returncode == 3 and result["diagnostics"][0]["code"] == expected
            ), result
        else:
            assert proc.returncode == 0 and result["ok"], result
        return result

    first, following = queue(), queue()
    marker = Path("/srv/orcheo/fault-dispatch.json")
    survivor = Path("/srv/orcheo/fault-survivor")
    marker.unlink(missing_ok=True)
    survivor.unlink(missing_ok=True)
    export = args.exports / "release.md"
    mtime = export.stat().st_mtime_ns
    start_probe(
        fault_unit,
        args.cli.parent / "python",
        ROOT / "project/checks/worker_fault_probe.py",
        "--marker",
        marker,
        "--survivor",
        survivor,
        kill_mode="process",
    )
    deadline = time.monotonic() + 20
    while not marker.exists() or not marker.stat().st_size:
        assert time.monotonic() < deadline, (
            "fault worker did not reach dispatch boundary"
        )
        time.sleep(0.05)
    detail = json.loads(marker.read_text())
    assert detail["cgroup"].endswith(fault_unit)
    pg = control(
        "runuser",
        "-u",
        "postgres",
        "--",
        "psql",
        "-d",
        "orcheo",
        "-Atc",
        f"SELECT pg_terminate_backend({int(detail['databasePid'])})",
    )
    assert pg.stdout.strip() == "t"
    before = replacement("WORKER_SLOT_HELD")
    control("systemctl", "kill", "--signal=SIGKILL", "--kill-whom=main", fault_unit)
    group = Path("/sys/fs/cgroup") / detail["cgroup"].lstrip("/")
    deadline = time.monotonic() + 10
    while Path(f"/proc/{detail['workerPid']}").exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert Path(f"/proc/{detail['survivorPid']}").exists(), (
        "upstream peer did not survive probe"
    )
    assert group.exists() and group.joinpath("cgroup.procs").read_text().strip()
    after = replacement("WORKER_CLEANUP_UNCONFIRMED")
    assert export.stat().st_mtime_ns == mtime
    control(
        "systemctl",
        "kill",
        "--signal=SIGKILL",
        "--kill-whom=all",
        fault_unit,
        check=False,
    )
    deadline = time.monotonic() + 10
    while group.exists() and group.joinpath("cgroup.procs").read_text().strip():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    replacement()
    recovered = cli("runs", "get", first["id"])
    successor = cli("runs", "get", following["id"])
    assert recovered["state"] == "unknown"
    assert successor["state"] == "succeeded"
    print(
        json.dumps(
            {
                "advisorySessionTerminated": True,
                "actualToolSurvivedWorker": True,
                "replacementWhileWorkerAlive": before["diagnostics"][0]["code"],
                "replacementWhileToolAlive": after["diagnostics"][0]["code"],
                "noWriteBeforeCleanup": True,
                "interrupted": recovered,
                "successor": successor,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
