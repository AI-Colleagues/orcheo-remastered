"""Linux CI supervisor for bounded Chromium dependency installation."""
import ctypes
import fcntl
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

LOCKS = (
    "/var/lib/apt/lists/lock", "/var/cache/apt/archives/lock",
    "/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock",
)
PATTERNS = {
    "package lock": (b"could not get lock", b"unable to acquire", b"lock is held"),
    "sudo unavailable": (b"sudo:", b"sudo: a password"),
    "repository or network": (b"failed to fetch", b"temporary failure resolving",
                              b"could not resolve", b"does not have a release file",
                              b"connection timed out", b"certificate verification failed"),
}


def enable_subreaper():
    # Adopt orphaned grandchildren, including children that create new sessions.
    if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:
        raise OSError("cannot enable child subreaper")


def drain(stream, categories):
    tail = b""
    with stream:
        while chunk := stream.read1(8192):
            data = (tail + chunk).lower()
            for category, patterns in PATTERNS.items():
                if any(pattern in data for pattern in patterns):
                    categories.add(category)
            tail = data[-256:]


def reap(proc):
    """Return true only when the launcher and all adopted children are gone."""
    if proc.poll() is None:
        return False
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if pid == 0:
            return False


def stop_tree(proc, grace):
    def signal_tree(sig):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        # Adopted children may have left the original process group.
        children = Path(f"/proc/self/task/{os.getpid()}/children").read_text().split()
        for child in children:
            try:
                os.kill(int(child), sig)
            except ProcessLookupError:
                pass

    for sig in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if reap(proc):
                return True
            signal_tree(sig)
            time.sleep(0.05)
    return reap(proc)


def attempt(command, timeout=240, grace=15):
    categories = set()
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True)
    reader = threading.Thread(target=drain, args=(proc.stdout, categories), daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if reap(proc):
            reader.join(timeout=1)
            return proc.returncode, categories, True
        time.sleep(0.05)
    categories.add("timeout")
    clean = stop_tree(proc, grace)
    if clean:
        reader.join(timeout=1)
    return 124, categories, clean


def locks_available(paths=LOCKS):
    files = []
    try:
        for path in paths:
            try:
                file = open(path, "r+")
            except FileNotFoundError:
                continue
            files.append(file)
            fcntl.lockf(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (OSError, BlockingIOError):
        return False
    finally:
        for file in files:
            file.close()


def wait_for_locks(paths=LOCKS, timeout=15):
    deadline = time.monotonic() + timeout
    while True:
        if locks_available(paths):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def main():
    enable_subreaper()
    command = [sys.executable, "-I", "-m", "playwright", "install-deps", "chromium"]
    for number in (1, 2):
        print(f"Chromium system dependencies: attempt {number}/2 (240s limit)", flush=True)
        status, categories, clean = attempt(command)
        if not clean:
            print("Chromium dependency setup failed: forced termination could not finish.")
            return 1
        if status == 0:
            print("Chromium system dependencies installed.")
            return 0
        if status == 124:
            categories.add("timeout")
        if status < 0:
            categories.add("terminated")
        print(f"Chromium dependency setup failed (exit {status}): "
              + (", ".join(sorted(categories)) or "installer error"), flush=True)
        if number == 1:
            if not wait_for_locks():
                print("Chromium dependency setup failed: package locks remain held.")
                return 1
            time.sleep(5)
            if not wait_for_locks():
                print("Chromium dependency setup failed: package locks remain held.")
                return 1
    print("Chromium dependency setup failed after two attempts; retry the failed job.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
