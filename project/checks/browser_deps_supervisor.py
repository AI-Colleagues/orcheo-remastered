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
shutdown_signal = None
shutdown_at = None
# GitHub Actions allows 7.5s after SIGINT, then 2.5s after SIGTERM.
# Leave time for sudo and the shell wrapper to exit before the runner kills them.
CANCEL_TERM_SECONDS = 1.5
CANCEL_TOTAL_SECONDS = 3.0


def request_shutdown(signum, _frame):
    # Do not raise inside Popen or cleanup. The main loop owns the child tree.
    global shutdown_signal, shutdown_at
    if shutdown_signal is None:
        shutdown_signal = signum
        shutdown_at = time.monotonic()


def install_signal_handlers():
    signal.signal(signal.SIGINT, request_shutdown)
    signal.signal(signal.SIGTERM, request_shutdown)


def interrupted_wait(seconds):
    deadline = time.monotonic() + seconds
    while shutdown_signal is None and time.monotonic() < deadline:
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    return shutdown_signal is None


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
        while True:
            # Cancellation can also arrive during ordinary timeout cleanup.
            # Bound both phases from the first signal, even in that case.
            if shutdown_at is not None:
                budget = CANCEL_TERM_SECONDS if sig == signal.SIGTERM else CANCEL_TOTAL_SECONDS
                deadline = min(deadline, shutdown_at + budget)
            if reap(proc):
                return True
            # Always send each signal at least once, even if the deadline
            # passed while the process was starting or the supervisor stalled.
            signal_tree(sig)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.05, remaining))
    return reap(proc)


def attempt(command, timeout=240, grace=15):
    if shutdown_signal is not None:
        return 128 + shutdown_signal, {"cancelled"}, True
    categories = set()
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True)
    reader = threading.Thread(target=drain, args=(proc.stdout, categories), daemon=True)
    finished = False
    try:
        reader.start()
        deadline = time.monotonic() + timeout
        while shutdown_signal is None and time.monotonic() < deadline:
            if reap(proc):
                finished = True
                reader.join(timeout=1)
                return proc.returncode, categories, True
            time.sleep(0.05)
        if shutdown_signal is not None:
            categories.add("cancelled")
            status = 128 + shutdown_signal
        else:
            categories.add("timeout")
            status = 124
        clean = stop_tree(proc, grace)
        finished = True
        if shutdown_signal is not None:
            categories.add("cancelled")
            status = 128 + shutdown_signal
        if clean:
            reader.join(timeout=1)
        return status, categories, clean
    finally:
        # Also clean up on unexpected exceptions after the child was launched.
        if not finished:
            stop_tree(proc, grace)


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
        if shutdown_signal is not None:
            return False
        if locks_available(paths):
            return True
        if time.monotonic() >= deadline:
            return False
        interrupted_wait(min(0.2, max(0, deadline - time.monotonic())))


def main():
    install_signal_handlers()
    enable_subreaper()
    command = [sys.executable, "-I", "-m", "playwright", "install-deps", "chromium"]
    for number in (1, 2):
        if shutdown_signal is not None:
            return 128 + shutdown_signal
        print(f"Chromium system dependencies: attempt {number}/2 (240s limit)", flush=True)
        status, categories, clean = attempt(command)
        if not clean:
            print("Chromium dependency setup failed: forced termination could not finish.")
            return 1
        if shutdown_signal is not None:
            print("Chromium dependency setup cancelled; child tree stopped.", flush=True)
            return 128 + shutdown_signal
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
                if shutdown_signal is not None:
                    return 128 + shutdown_signal
                print("Chromium dependency setup failed: package locks remain held.")
                return 1
            if not interrupted_wait(5):
                return 128 + shutdown_signal
            if not wait_for_locks():
                if shutdown_signal is not None:
                    return 128 + shutdown_signal
                print("Chromium dependency setup failed: package locks remain held.")
                return 1
    print("Chromium dependency setup failed after two attempts; retry the failed job.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
