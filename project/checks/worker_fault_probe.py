"""Test-only crash probe at the durable write dispatch boundary."""

import argparse
import json
import os
import threading
import subprocess
import sys
import time
from pathlib import Path

from orcheo.cli import local_service
from orcheo.mcp import StdioSession, launch
from orcheo.worker import Worker, current_cgroup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--marker", type=Path, required=True)
    parser.add_argument("--survivor", type=Path, required=True)
    args = parser.parse_args()
    service = local_service()
    worker = Worker(service)
    original = StdioSession.send_call

    def stop_after_reservation(session, qualified, arguments):
        if qualified == "filesystem.write_file":
            # Make an actual upstream server survive the worker on purpose.
            # The helper keeps its input open. This test child remains in
            # the unit cgroup but omits production's die-with-parent flag.
            with service.storage.connect() as conn:
                binding = next(
                    row["record"]
                    for row in conn.execute(
                        "SELECT record FROM connections WHERE workspace_id=%s",
                        (service.workspace,),
                    )
                    if row["record"]["package"] == "filesystem"
                )
            profile = service.profiles[binding["profile"]]
            command, env = launch(profile, binding, testing=True)
            command.remove("--die-with-parent")
            helper = """import json,subprocess,sys,time
from pathlib import Path
command=json.loads(sys.argv[1]); marker=Path(sys.argv[2])
child=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
marker.write_text(str(child.pid))
try: time.sleep(120)
finally:
    child.terminate()
    child.wait(timeout=5)
"""
            subprocess.Popen(
                [sys.executable, "-c", helper, json.dumps(command), str(args.survivor)],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            for _ in range(100):
                if args.survivor.exists():
                    break
                time.sleep(0.02)
            assert args.survivor.exists()
            args.marker.write_text(
                json.dumps(
                    {
                        "workerPid": os.getpid(),
                        "databasePid": worker.session.info.backend_pid,
                        "toolPid": session.process.pid,
                        "survivorPid": int(args.survivor.read_text()),
                        "cgroup": current_cgroup(),
                    }
                )
            )
            # A blocked hook cannot be briefly resumed by systemd's
            # signal handling while the operator terminates the worker.
            threading.Event().wait(120)
            raise RuntimeError("fault probe was not terminated")
        return original(session, qualified, arguments)

    StdioSession.send_call = stop_after_reservation
    worker.serve(once=True)


if __name__ == "__main__":
    main()
