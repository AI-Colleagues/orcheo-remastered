"""Run Orcheo services with source watching for local development."""

import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "orcheo"
SERVICES = ("api", "worker", "beat")
COMMANDS = {"api": "serve", "worker": "worker", "beat": "beat"}


def snapshot():
    """Track package files, including additions and deletions."""
    result = {}
    for path in SOURCE.rglob("*"):
        if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
            continue
        try:
            if path.is_file():
                stat = path.stat()
                result[path] = (stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            pass
    return result


def changed_files(before, after):
    return {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}


def start_service(name, synthetic, env):
    command = [sys.executable, "-m", "orcheo.cli", COMMANDS[name]]
    if name == "api":
        command.append("--dev-reload")
    if name in ("api", "worker"):
        command.append("--synthetic" if synthetic else "--development")
    print(f"[dev] Starting {name}", flush=True)
    return subprocess.Popen(command, cwd=ROOT, env=env, start_new_session=True)


def stop_services(processes):
    """Give services time to shut down before cleaning up their process groups."""
    for name, process in processes.items():
        if process.poll() is None:
            print(f"[dev] Stopping {name}", flush=True)
            process.terminate()
    deadline = time.monotonic() + 30
    for process in processes.values():
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            pass
    for process in processes.values():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic", action="store_true",
                        help="Use the legacy controlled test runtime instead of local development")
    parser.add_argument("--services", nargs="+", choices=SERVICES, default=list(SERVICES),
                        help="Services to launch (default: api worker beat)")
    args = parser.parse_args()
    selected = tuple(name for name in SERVICES if name in args.services)
    stopping = False

    def request_stop(*_):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    processes = {}
    with tempfile.TemporaryDirectory(prefix="orcheo-dev-") as cache:
        # Avoid stale bytecode after quick edits within the same timestamp tick.
        env = dict(os.environ, PYTHONPYCACHEPREFIX=cache, PYTHONDONTWRITEBYTECODE="1")
        previous = snapshot()
        try:
            for name in selected:
                processes[name] = start_service(name, args.synthetic, env)
            reported = set()
            while not stopping:
                time.sleep(0.3)
                for name, process in processes.items():
                    if process.poll() is not None and name not in reported:
                        print(f"[dev] {name} exited with status {process.returncode}; "
                              "waiting for a source change", flush=True)
                        reported.add(name)
                current = snapshot()
                if current == previous:
                    continue
                # Wait for the editor to finish writing before restarting.
                while not stopping:
                    time.sleep(0.3)
                    settled = snapshot()
                    if settled == current:
                        break
                    current = settled
                if stopping:
                    break
                changes = changed_files(previous, current)
                previous = current
                console_only = all(path.is_relative_to(SOURCE / "console") for path in changes)
                restart = tuple(name for name in selected if not console_only or name == "api")
                if not restart:
                    continue
                old = {name: processes[name] for name in restart}
                stop_services(old)
                for name in restart:
                    del processes[name]
                if stopping:
                    break
                for name in restart:
                    processes[name] = start_service(name, args.synthetic, env)
                    reported.discard(name)
        finally:
            stop_services(processes)


if __name__ == "__main__":
    main()
