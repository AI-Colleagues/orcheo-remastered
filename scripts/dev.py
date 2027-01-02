"""Run Orcheo services with source watching for local development."""

import argparse
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time

from dev_setup import prepare_environment


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" / "orcheo"
SERVICES = ("api", "worker", "beat")
COMMANDS = {"api": "serve", "worker": "worker", "beat": "beat"}


def load_environment(path):
    """Read simple dotenv assignments without executing shell code."""
    values = {}
    for number, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        name, separator, value = line.partition("=")
        name = name.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"Invalid assignment on line {number}")
        parts = shlex.split(value, comments=True, posix=True)
        if len(parts) > 1:
            raise ValueError(f"Quote values containing spaces on line {number}")
        values[name] = parts[0] if parts else ""
    return values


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


def configure_profiles(settings):
    """Use a private profile store for development unless explicitly configured."""
    if settings.get("ORCHEO_PROFILES"):
        return
    directory = ROOT / ".orcheo-dev"
    if directory.is_symlink():
        raise ValueError("The development configuration directory must not be a symbolic link.")
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / "profiles.toml"
    contents = "[profiles]\n"
    legacy = directory / "profiles.json"
    if not path.exists() and legacy.is_symlink():
        raise ValueError("The legacy development profile store must not be a symbolic link.")
    if not path.exists() and legacy.is_file():
        from orcheo.core import Diagnostic
        from orcheo.profile_store import migrate_profiles

        try:
            migrate_profiles(legacy, path)
        except Diagnostic:
            raise ValueError("Could not safely migrate the development profile registry.") from None
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        if path.is_symlink() or not path.is_file():
            raise ValueError("The development profile store must be a regular file.") from None
    else:
        with os.fdopen(fd, "w") as file:
            file.write(contents)
    settings["ORCHEO_PROFILES"] = str(path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--synthetic", action="store_true",
                        help="Use the legacy controlled test runtime instead of local development")
    parser.add_argument("--services", nargs="+", choices=SERVICES, default=list(SERVICES),
                        help="Services to launch (default: api worker beat)")
    parser.add_argument("--env-file", type=Path, help="Read settings from this file (default: .env)")
    args = parser.parse_args()
    env_file = args.env_file or ROOT / ".env"
    try:
        settings = load_environment(env_file) if env_file.exists() else {}
    except (OSError, ValueError):
        parser.error("could not read the environment file or parse its assignments")
    settings.update(os.environ)
    settings.setdefault("ORCHEO_SHARED_WORKSPACES", "1")
    try:
        configure_profiles(settings)
        prepare_environment(settings, env_file.absolute(), ROOT)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"[dev] Setup failed: {exc}\n")
    except (KeyboardInterrupt, EOFError):
        parser.exit(1, "\n[dev] Setup cancelled\n")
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
        env = dict(settings, PYTHONPYCACHEPREFIX=cache, PYTHONDONTWRITEBYTECODE="1")
        previous = snapshot()
        try:
            for name in selected:
                processes[name] = start_service(name, args.synthetic, env)
            if "api" in selected:
                print(f"[dev] Console: http://localhost:{env.get('ORCHEO_PORT', '5230')}/ui/", flush=True)
                print("[dev] Sign in with your configured ORCHEO_TOKEN", flush=True)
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
