"""Resource-limited PDF text extraction for mailbox attachments."""
import io
import resource
import subprocess
import sys
import threading

from .mail_contracts import Refused


def extract(data, limit):
    if len(data) > 500000 or not 500 <= limit <= 100001:
        raise Refused()
    try:
        process = subprocess.Popen(
            [sys.executable, "-I", "-m", "orcheo.mail_pdf", str(limit)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env={},
        )
        stop = threading.Event()
        def monitor():
            # macOS does not support lowering RLIMIT_AS. Monitor resident
            # memory there and terminate the child if it exceeds the budget.
            while not stop.wait(0.05) and process.poll() is None:
                try:
                    rss = subprocess.check_output(
                        ["/bin/ps", "-o", "rss=", "-p", str(process.pid)],
                        stderr=subprocess.DEVNULL, timeout=1, env={},
                    )
                    if int(rss.strip() or b"0") > 512 * 1024:
                        process.kill()
                        return
                except (OSError, ValueError, subprocess.SubprocessError):
                    process.kill()
                    return
        watcher = None
        if sys.platform == "darwin":
            watcher = threading.Thread(target=monitor, daemon=True)
            watcher.start()
        try:
            output, _ = process.communicate(data, timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
        finally:
            stop.set()
            if watcher:
                watcher.join(timeout=2)
        if process.returncode:
            raise Refused()
        return output.decode("utf-8")
    except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
        raise Refused() from None


def main():
    from pypdf import PdfReader

    # Fail closed if resource limits cannot be installed.
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    if sys.platform != "darwin":
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
    limit = min(int(sys.argv[1]), 100001)
    data = sys.stdin.buffer.read(500001)
    if len(data) > 500000:
        raise ValueError()
    reader = PdfReader(io.BytesIO(data), strict=True)
    if reader.is_encrypted:
        raise ValueError()
    parts, remaining = [], limit
    for page in reader.pages[:50]:
        text = (page.extract_text() or "")[:remaining]
        parts.append(text)
        remaining -= len(text)
        if remaining <= 0:
            break
    sys.stdout.buffer.write("\n".join(parts)[:limit].encode())


if __name__ == "__main__":
    main()
